"""#3808 — the installer must install CAPTURE, per harness, idempotently.

The capture hook is fail-open, so a missing or mistyped install files no
sessions and reports no error.

Every test here drives the REAL installer (``tortoise.capture_install``) or the
REAL CLI and asserts the **resolved outcome on disk** — file bytes, mode, the
merged ``settings.json``, exit code, mtime — never source text.  Each
docstring names the mutation that turns it RED; all mutations were verified RED
during the review cycle.  A test that cannot RED is a false PASS and does not
belong here.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tortoise import capture_install, hook_install
from tortoise.capture_install import (
    CAPTURE_SEAM,
    CLAUDE_CAPTURE_HOOKS,
    CLAUDE_PER_TURN_TIMEOUT,
    CLAUDE_TIMEOUT,
    install_capture,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "tortoise" / "claude-hooks"
_PI_SRC = _REPO_ROOT / "tortoise" / "pi-hooks" / capture_install.PI_EXTENSION_NAME
#: The READ half of the Pi seam (#2119), resolved off the contract rather than a
#: second hand-written path — a path list copied out of the contract is exactly
#: what drifts (the `ARTIFACT_CONTRACTS` / #5351 lesson).
_PI_READ_SEAM_SRC = hook_install.ARTIFACT_CONTRACTS["pi"].volunteer_source
_DASHBOARD = _REPO_ROOT / "website" / "apps" / "dashboard" / "src" / "harnesses.js"
_PY = sys.executable

# The shipped hook scripts, byte-for-byte — the install copies these.
_START = (_HOOKS_DIR / "session-start.sh").read_bytes()
_END = (_HOOKS_DIR / "session-end.sh").read_bytes()
_PI = _PI_SRC.read_bytes()


def _run(argv, env, cwd, timeout=180):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.fixture
def home(tmp_path) -> Path:
    """An isolated HOME — nothing in the installer may touch the real one."""
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def cli(tmp_path, home):
    """A CLI runner whose HOME is a temp dir and whose project root is temp."""
    root = tmp_path / "proj"
    root.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        # Hermetic: a CODEX_HOME in the ambient env would send the codex
        # capture install into the REAL ~/.codex. Empty ⇒ ~/.codex under the
        # temp HOME.
        "CODEX_HOME": "",
    }
    return lambda *argv: _run(argv, env, root), root, home


def _settings(root: Path) -> dict:
    return json.loads((root / ".claude" / "settings.json").read_text())


def _mtimes(root: Path) -> dict[str, int]:
    hooks = root / ".claude" / "hooks"
    out = {p.name: p.stat().st_mtime_ns for p in hooks.iterdir()}
    out["settings.json"] = (root / ".claude" / "settings.json").stat().st_mtime_ns
    return out


# ── claude: the artifact ────────────────────────────────────────────────


def test_claude_install_writes_both_hooks_executable_and_merges_the_timeout(tmp_path):
    """Mutation: skip the chmod (mode lands 0644) — or drop a script from
    CLAUDE_SCRIPTS (the file never appears)."""
    res = install_capture("claude", root=tmp_path)

    assert res.ok, res.error
    assert res.changed
    for name, payload in (("session-start.sh", _START), ("session-end.sh", _END)):
        dst = tmp_path / ".claude" / "hooks" / name
        assert dst.is_file(), f"{name} was not installed"
        assert dst.read_bytes() == payload, f"{name} is not the shipped artifact"
        assert dst.stat().st_mode & stat.S_IXUSR, f"{name} is not executable"

    cfg = _settings(tmp_path)
    for event, name in (("SessionStart", "session-start.sh"),
                        ("SessionEnd", "session-end.sh")):
        entries = cfg["hooks"][event]
        assert len(entries) == 1, f"{event} has {len(entries)} entries, expected 1"
        assert entries[0]["matcher"] == ""
        inner = entries[0]["hooks"][0]
        assert inner["type"] == "command"
        assert inner["command"] == f".claude/hooks/{name}"
        # The #3754/#3801 load-bearing timeout — without it Claude Code
        # cancels the SessionEnd hook at its 1.5s default and files nothing.
        assert inner["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_preserves_unrelated_settings_and_foreign_hooks(tmp_path):
    """Merge, never overwrite. Mutation: `data = {}` in `_load_settings`
    (every unrelated key and the user's own PreToolUse hook vanish)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    existing = {
        "enableAllProjectHooks": True,
        "model": "opus",
        "hooks": {
            "PreToolUse": [{"matcher": "Edit", "hooks": [
                {"type": "command", "command": "lint.sh"}]}],
            "SessionEnd": [{"matcher": "", "hooks": [
                {"type": "command", "command": "my-own-teardown.sh"}]}],
        },
    }
    target.write_text(json.dumps(existing))

    res = install_capture("claude", root=tmp_path)

    assert res.ok, res.error
    cfg = _settings(tmp_path)
    assert cfg["enableAllProjectHooks"] is True
    assert cfg["model"] == "opus"
    assert cfg["hooks"]["PreToolUse"] == existing["hooks"]["PreToolUse"]
    # the foreign SessionEnd hook survives, and ours is ADDED alongside it
    commands = [h["command"] for e in cfg["hooks"]["SessionEnd"]
                for h in e["hooks"]]
    assert "my-own-teardown.sh" in commands
    assert ".claude/hooks/session-end.sh" in commands


def test_claude_install_is_a_clean_no_op_on_rerun(tmp_path):
    """This path is also the upgrade path: a second run must write nothing.

    Mutation: drop the `_is_regular_unchanged` guard (both hooks are rewritten
    and both mtimes move) — or append unconditionally in
    `merge_capture_hooks` (the entry count doubles)."""
    install_capture("claude", root=tmp_path)
    before = _mtimes(tmp_path)
    count_before = {e: len(v) for e, v in _settings(tmp_path)["hooks"].items()
                    if e in ("SessionStart", "SessionEnd")}

    # mtime granularity: prove the guard does not merely rewrite identical bytes
    second = install_capture("claude", root=tmp_path)

    assert second.ok, second.error
    assert second.changed is False, f"second run reported changes: {second.actions}"
    assert second.actions == ()
    assert _mtimes(tmp_path) == before, "a re-run rewrote files it should have skipped"
    after = {e: len(v) for e, v in _settings(tmp_path)["hooks"].items()
             if e in ("SessionStart", "SessionEnd")}
    assert after == count_before == {"SessionStart": 1, "SessionEnd": 1}


def test_claude_install_repairs_a_timeoutless_registration_in_place(tmp_path):
    """An already-registered hook with NO timeout is repaired, not duplicated.

    Mutation: drop the `existing["timeout"] = timeout` branch (the install
    leaves the un-timed entry — the #3801 silent-loss shape)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionStart": [{
        "matcher": "", "hooks": [
            {"type": "command", "command": ".claude/hooks/session-start.sh"}],
    }]}}))

    res = install_capture("claude", root=tmp_path)

    assert res.ok, res.error
    entries = _settings(tmp_path)["hooks"]["SessionStart"]
    assert len(entries) == 1, "the existing registration was duplicated"
    assert entries[0]["hooks"][0]["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_never_lowers_a_higher_user_timeout(tmp_path):
    """Mutation: `if current != timeout: set` (a deliberate 120s budget is
    silently downgraded to 60)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [
            {"type": "command", "command": ".claude/hooks/session-end.sh",
             "timeout": 120}],
    }]}}))

    install_capture("claude", root=tmp_path)

    inner = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert inner["timeout"] == 120


# ── claude: "is this entry ours?" — the #3866 classification contract ──
#
# `tortoise hooks status` (#3866) and this installer must answer the question
# identically: a divergence leaves an install that one calls current and the
# other calls drifted — or, worse, one that neither can see is not capturing.
# Each test below pins one shape #3866 classifies as NOT ours.


def test_claude_install_repairs_ours_wherever_it_sits_in_the_entry_array(tmp_path):
    """Ours may sit BEHIND a foreign hook in the same event array.

    Mutation: inspect only `entry["hooks"][0]` (ours is missed, a second
    registration is appended, and Claude Code runs the hook twice)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [
            {"type": "command", "command": "my-own-teardown.sh"},
            {"type": "command", "command": ".claude/hooks/session-end.sh"},
        ],
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    assert len(entries) == 1, "ours was not recognised behind the foreign hook"
    commands = [h["command"] for h in entries[0]["hooks"]]
    assert commands == ["my-own-teardown.sh", ".claude/hooks/session-end.sh"]
    assert entries[0]["hooks"][1]["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_rejects_a_flat_event_level_entry(tmp_path):
    """A flat ``{type, command}`` at the EVENT level is NOT a registration —
    Claude Code silently ignores it.

    Mutation: accept the flat shape as ours (the install reports success, the
    harness still captures nothing, and `tortoise hooks status` calls the same
    file `missing-hook-entry`)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "type": "command", "command": ".claude/hooks/session-end.sh",
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    flat = [e for e in entries if "hooks" not in e]
    assert len(flat) == 1, "the user's flat entry was removed"
    proper = [e for e in entries if "hooks" in e]
    assert len(proper) == 1, "no valid registration was appended"
    assert proper[0]["hooks"][0]["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_ignores_a_handler_without_type(tmp_path):
    """A handler with a command but no ``type`` is ignored by the harness.

    Mutation: drop the `type != "command"` gate (the entry is "repaired" with
    a timeout but never runs — the silent-loss shape)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionStart": [{
        "matcher": "", "hooks": [
            {"command": ".claude/hooks/session-start.sh"}],
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionStart"]
    typed = [h for e in entries for h in e.get("hooks", [])
             if h.get("type") == "command"
             and h.get("command") == ".claude/hooks/session-start.sh"]
    assert len(typed) == 1, "no valid typed registration was added"
    assert typed[0]["timeout"] == CLAUDE_TIMEOUT
    # the user's untyped handler is left exactly as it was found — repairing it
    # in place would setdefault a type on an entry we never registered
    untyped = [h for e in entries for h in e.get("hooks", [])
               if "type" not in h]
    assert untyped == [{"command": ".claude/hooks/session-start.sh"}], (
        "the untyped foreign handler was mutated instead of left alone")


def test_claude_install_ignores_a_foreign_hook_at_the_same_basename(tmp_path):
    """A DIFFERENT project's `session-end.sh` merely shares our basename.

    Mutation: basename-only matching (our timeout is stamped on the foreign
    hook and ours is never registered — capture is lost while the install
    reports success)."""
    vendor = tmp_path / "vendor" / ".claude" / "hooks"
    vendor.mkdir(parents=True)
    (vendor / "session-end.sh").write_text("#!/bin/sh\nexit 0\n")
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [
            {"type": "command",
             "command": "vendor/.claude/hooks/session-end.sh"}],
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    foreign = [h for e in entries for h in e.get("hooks", [])
               if h["command"] == "vendor/.claude/hooks/session-end.sh"]
    assert len(foreign) == 1
    assert "timeout" not in foreign[0], "our timeout was stamped on a foreign hook"
    ours = [h for e in entries for h in e.get("hooks", [])
            if h["command"] == ".claude/hooks/session-end.sh"]
    assert len(ours) == 1, "our own registration was never added"
    assert ours[0]["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_ignores_a_mention_of_our_hook_in_an_argument(tmp_path):
    """``cat .claude/hooks/session-end.sh`` names our hook; it does not RUN it.

    Mutation: match any token instead of only executable-position ones (ours
    is never registered and capture is lost)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [
            {"type": "command", "command": "cat .claude/hooks/session-end.sh"}],
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    ours = [h for e in entries for h in e.get("hooks", [])
            if h["command"] == ".claude/hooks/session-end.sh"]
    assert len(ours) == 1, "our own registration was never added"
    assert ours[0]["timeout"] == CLAUDE_TIMEOUT


def test_claude_install_accepts_the_project_dir_variable_form(tmp_path):
    """``$CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh`` is a registration
    of OURS (the form Claude Code documents) — it must be repaired in place,
    never duplicated.

    Mutation: always append when the token cannot be resolved (an already
    registered hook is added a second time and runs twice)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [{
            "type": "command",
            "command": "$CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh",
        }],
    }]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    assert len(entries) == 1, "the existing registration was duplicated"
    inner = entries[0]["hooks"][0]
    assert inner["command"] == "$CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh"
    assert inner["timeout"] == CLAUDE_TIMEOUT


#: Modes that are all "not installed" for a hook Claude Code, the OWNER,
#: must execute directly.  `0o644` has no exec bit at all; `0o601` is owner-rw
#: + OTHERS-exec (the exact reproduction in #4000); `0o410` is owner-read +
#: GROUP-exec, i.e. a non-owner exec bit is the ONLY exec bit.  The last two
#: are what made "any exec bit" (`st_mode & 0o111`) a silent false success: the
#: owner still cannot run the hook while the installer reports it already
#: correct.  `0o410` rather than a bare `0o010` because an owner-unreadable
#: file never reaches the repair path — the foreign-install guard cannot verify
#: its bytes and refuses it (#4000 scoping note).
_UNRUNNABLE_HOOK_MODES = (0o644, 0o601, 0o410)


@pytest.mark.parametrize("mode", _UNRUNNABLE_HOOK_MODES,
                         ids=[f"{m:o}" for m in _UNRUNNABLE_HOOK_MODES])
def test_claude_install_repairs_a_missing_exec_bit(tmp_path, mode):
    """Bytes identical but no OWNER exec bit is NOT "already installed".

    Claude Code executes `.claude/hooks/<name>` directly, and the fail-open
    script swallows the permission error — so a hook that lost its exec bit
    (a `cp` without `chmod`, a zip/tarball checkout) files nothing while the
    install reports success.

    The repair must test the OWNER's bit (`stat.S_IXUSR`), the same bit the
    assertion below makes: an any-exec-bit test (`st_mode & 0o111`) passes for
    `0o601`/`0o410`, where a non-owner exec bit is the only exec bit and
    `os.access(hook, os.X_OK)` is False, so the second install returns
    ``changed=False, actions=()`` on an unexecutable hook (#4000).

    Mutation: change the guard back to `st_mode & 0o111` — the `0o601`/`0o410`
    cases RED (`changed` stays False); or treat identical bytes as unchanged
    without checking the mode at all — every case REDs."""
    install_capture("claude", root=tmp_path)
    hooks = [tmp_path / ".claude" / "hooks" / name
             for name in ("session-start.sh", "session-end.sh")]
    for hook in hooks:
        os.chmod(hook, mode)

    res = install_capture("claude", root=tmp_path)

    assert res.ok, res.error
    assert res.changed is True, (
        f"the lost owner exec bit was not repaired from mode {mode:o}")
    for hook in hooks:
        assert hook.stat().st_mode & stat.S_IXUSR, f"{hook.name} is still unrunnable"
        assert os.access(hook, os.X_OK), (
            f"{hook.name} is not executable by its owner (mode "
            f"{hook.stat().st_mode & 0o777:o})")
        assert hook.read_bytes() in (_START, _END)


def test_claude_install_never_lowers_a_higher_float_timeout(tmp_path):
    """A float budget above 60 is a real budget and must not be lowered.

    Mutation: `not isinstance(current, int)` (a `120.0` timeout is rewritten
    to `60` — the same silent downgrade the int case guards against)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{
        "matcher": "", "hooks": [
            {"type": "command", "command": ".claude/hooks/session-end.sh",
             "timeout": 120.0}],
    }]}}))

    install_capture("claude", root=tmp_path)

    inner = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert inner["timeout"] == 120.0


def test_claude_install_refuses_a_non_regular_file_at_a_hook_path(tmp_path):
    """A directory at a hook path is refused, not written through (and not a
    bare traceback).

    Mutation: drop the `_refuse_non_regular` preflight (`os.replace` raises
    `IsADirectoryError` out of `install_capture` instead of returning the
    documented populated `error`)."""
    blocker = tmp_path / ".claude" / "hooks" / "session-start.sh"
    blocker.mkdir(parents=True)

    res = install_capture("claude", root=tmp_path)

    assert not res.ok
    assert "not a regular file" in res.error
    assert blocker.is_dir()


def test_claude_install_refuses_a_foreign_hook_and_keeps_it(tmp_path):
    """A differing, non-Tortoise ``session-end.sh`` is another product's
    hook: refuse the WHOLE install (nothing written) instead of silently
    replacing it — exactly what ``hook_install.upgrade_install`` does on the
    same tree.

    Mutation: drop the ``_foreign_install_refusal`` preflight — the foreign
    bytes are overwritten by the shipped script and the call reports success."""
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    foreign = hooks / "session-end.sh"
    foreign.write_text("#!/bin/sh\necho not-tortoise\n")

    res = install_capture("claude", root=tmp_path)

    assert not res.ok, "a foreign hook was silently replaced"
    assert "does not look like a Tortoise artifact" in res.error, res.error
    assert foreign.read_text() == "#!/bin/sh\necho not-tortoise\n", (
        "the foreign hook's bytes were destroyed")
    # The refusal is atomic — the other script was not written either, and no
    # ``.bak`` was created for a file we never touched.
    assert not (hooks / "session-start.sh").exists()
    assert not (hooks / "session-end.sh.bak").exists()


def test_claude_install_backs_up_a_stale_tortoise_hook(tmp_path):
    """A differing copy that IS a Tortoise hook (an older or locally edited
    install) is preserved as ``<name>.bak`` before the shipped bytes replace
    it — the ``hook_install.upgrade_install`` contract.

    Mutation: remove the backup write from the install loop — the old bytes
    are destroyed silently."""
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    stale = _END + b"\n# locally edited - still a Tortoise hook\n"
    (hooks / "session-end.sh").write_bytes(stale)

    res = install_capture("claude", root=tmp_path)

    assert res.ok, res.error
    backup = hooks / "session-end.sh.bak"
    assert backup.exists(), res.actions
    assert backup.read_bytes() == stale, "the differing copy was not preserved"
    assert (hooks / "session-end.sh").read_bytes() == _END
    assert any("backed up" in a for a in res.actions), res.actions


# ── claude: failure modes (fail LOUDLY) ─────────────────────────────────


def test_claude_install_refuses_to_clobber_invalid_settings(tmp_path):
    """Mutation: `except ValueError: data = {}` — the user's file is silently
    replaced with `{"hooks": {...}}` and their settings are gone."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text("{ this is not json")

    res = install_capture("claude", root=tmp_path)

    assert not res.ok
    assert "not valid JSON" in res.error
    assert target.read_text() == "{ this is not json", "the file was modified"


def test_claude_install_refuses_a_settings_symlink_that_escapes_the_root(tmp_path):
    """A symlinked settings.json pointing outside the project is refused.

    Mutation: remove the `_symlink_escape` call — the symlink is silently
    REPLACED by a project-local regular file, detaching the user's shared
    (e.g. global) settings file.  The guard is NOT what protects the outside
    file from being written THROUGH: `_atomic_bytes` writes a same-dir temp and
    `os.replace`s it onto the path, which swaps the directory entry and never
    follows the link (contrast the read-hook install, whose
    `target.write_text` DOES follow a symlink).  What the guard prevents is the
    silent severance — the link becomes a stale local copy while the real
    shared config keeps diverging."""
    outside = tmp_path / "outside" / "settings.json"
    outside.parent.mkdir()
    outside.write_text('{"hooks": {}}')
    root = tmp_path / "proj"
    settings = root / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.symlink_to(outside)

    res = install_capture("claude", root=root)

    assert not res.ok
    assert "Refusing" in res.error
    assert "session-end.sh" in res.error or "settings.json" in res.error
    # The symlink survives the refusal...
    assert settings.is_symlink(), "the symlink was replaced by a regular file"
    assert settings.resolve() == outside
    # ...and the outside file is untouched (it was never at risk from the write
    # itself — the guard prevents the severance, not a write-through).
    assert outside.read_text() == '{"hooks": {}}'


def test_claude_install_refuses_a_symlink_loop_instead_of_raising(tmp_path):
    """A symlink cycle under the install root is a refusal, not a traceback.

    Py3.12 ``Path.resolve()`` raises ``RuntimeError`` (deliberately, not
    ``OSError``) on a symlink loop, and ``install_capture`` only caught
    ``OSError`` — so a project whose ``.claude`` links to itself escaped the
    module's documented populated-error contract as a CLI traceback.

    Mutation: remove the ``except (OSError, RuntimeError)`` guard around
    ``_symlink_escape``'s ``resolve()`` — this call raises ``RuntimeError``
    instead of returning ``ok=False`` with a populated error."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".claude").symlink_to(".claude")  # a self-loop

    res = install_capture("claude", root=root)

    assert not res.ok, "a symlink loop reported success"
    assert "Refusing" in res.error, res.error
    assert "symlink loop" in res.error, res.error
    assert (root / ".claude").is_symlink(), "the cyclic link was replaced"


def test_claude_install_fails_loudly_when_the_hooks_path_is_not_a_directory(tmp_path):
    """An install that cannot write the hook must NOT report success.

    The guard that carries this test's signal is ``_preflight_probe``'s
    ``is_dir`` refusal (the write-free probe), NOT ``_preflight_writable``.

    Mutation: neutralize ``_preflight_probe``'s ``is_dir`` refusal — the
    refusal then falls through to ``_preflight_writable``'s ``mkdir``
    ``FileExistsError`` ("cannot create …"), and ``"not a directory"``
    REDs.  Swallowing the ``OSError`` in ``_preflight_writable`` (or skipping
    it entirely) does NOT RED this test, because the probe refuses first —
    naming that mutation was #4001 R29."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "hooks").write_text("")  # a FILE where the dir goes

    res = install_capture("claude", root=tmp_path)

    assert not res.ok, "an impossible install reported success"
    assert "not a directory" in res.error
    assert (tmp_path / ".claude" / "hooks").is_file()


def test_claude_install_fails_loudly_when_a_shipped_hook_is_missing(tmp_path, monkeypatch):
    """A package that lost its hook must fail, never install half a seam.

    Mutation: drop the `if not src.is_file()` guard (the copy raises
    FileNotFoundError, or — worse — the settings half is written anyway)."""
    empty = tmp_path / "empty-package"
    empty.mkdir()
    monkeypatch.setattr(capture_install, "PACKAGE_DIR", empty)

    res = install_capture("claude", root=tmp_path / "proj")

    assert not res.ok
    assert "not found" in res.error
    assert not (tmp_path / "proj" / ".claude").exists(), "half an install was left behind"


def test_claude_install_turns_a_write_time_oserror_into_a_populated_error(
        tmp_path, monkeypatch):
    """The DANGEROUS ordering: the hook scripts land, then the
    ``settings.json`` write fails at ``os.replace`` (an immutable target —
    ``chflags uchg``, ``EROFS``/``ENOSPC``/``EDQUOT``).  The script half is on
    disk by then, so a swallowed error would leave the project HALF-INSTALLED
    with no registration and no signal; the call must instead come back as a
    populated error naming the half-install.

    Mutation: wrap the settings write in a bare ``except OSError: pass`` (or
    return the success ``InstallResult``) — the call returns ``ok=True`` and
    the half-install is silent, so ``not res.ok`` / ``NOT fully installed``
    RED while the script half is already on disk."""
    settings_path = tmp_path / ".claude" / "settings.json"
    real_replace = capture_install.os.replace

    def boom(src, dst, *args, **kwargs):
        # Fail ONLY the settings write — the scripts must land first, so the
        # test exercises the half-install ordering rather than a first-write
        # failure that never reaches the dangerous state.
        if Path(dst) == settings_path:
            raise PermissionError(1, "Operation not permitted", str(dst))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(capture_install.os, "replace", boom)

    res = install_capture("claude", root=tmp_path)

    assert not res.ok, "a failed write reported success"
    assert "install failed" in res.error, res.error
    assert "PermissionError" in res.error, res.error
    assert "NOT fully installed" in res.error, res.error
    # The dangerous half is REAL: both scripts were written and chmodded
    # before the settings write failed — the error is the ONLY thing telling
    # the user the seam is incomplete.
    for name in ("session-start.sh", "session-end.sh"):
        script = tmp_path / ".claude" / "hooks" / name
        assert script.is_file(), f"{name} was not written before the failure"
        assert script.stat().st_mode & stat.S_IXUSR, f"{name} is not owner-executable"
    # The registration write failed, so no settings.json was left behind.
    assert not settings_path.exists()


def test_capture_install_turns_a_deep_json_recursionerror_into_a_populated_error(
        tmp_path):
    """``install_capture`` called DIRECTLY on a deeply nested
    ``settings.json`` must not raise — the failure is a populated
    ``InstallResult.error``.

    ``json.loads`` raises ``RecursionError`` (a ``RuntimeError``, not an
    ``OSError``) on a deeply nested document, and ``_load_settings`` catches
    ``ValueError`` only, so the failure reaches ``install_capture``'s boundary
    — which caught ``OSError`` alone and let it escape the public API,
    contradicting the module's "every failure path populates
    ``InstallResult.error``" contract (#3999).

    GAP THIS CLOSES: the ``deep-json-recursionerror`` case in
    ``tests/test_platform_seams.py`` runs through ``_read_hook_refusal`` (the
    READ half's boundary), so it cannot RED for THIS module.  This test calls
    ``install_capture`` directly.

    Mutation: narrow the boundary back to ``except OSError`` — ``RecursionError``
    escapes and this call raises instead of returning a populated error."""
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b"[" * 100_000 + b"]" * 100_000)

    res = install_capture("claude", root=tmp_path)

    assert not res.ok, "a RecursionError was reported as a successful install"
    assert res.error, "the RecursionError path returned no populated error"
    assert "RecursionError" in res.error, res.error


def test_capture_install_reraises_memory_error(tmp_path, monkeypatch):
    """``MemoryError`` is the one failure a refusal is the wrong answer for
    (the refusal message itself allocates), so the boundary re-raises it
    rather than converting it — the SAME form the read half's boundary uses.

    Mutation: drop the ``except MemoryError: raise`` clause — the following
    ``except Exception`` swallows it into a populated error and this
    ``pytest.raises`` REDs."""
    def _oom(*_args, **_kwargs):
        raise MemoryError("pretend the process cannot allocate")

    monkeypatch.setattr(capture_install, "_install_claude", _oom)

    with pytest.raises(MemoryError):
        install_capture("claude", root=tmp_path)


def test_claude_write_failure_is_loud_at_the_cli_seam(tmp_path, monkeypatch, capsys):
    """The CLI layer reports the write failure as ``Capture install FAILED``
    with a non-zero exit — never a traceback.

    Mutation: let the ``OSError`` escape ``install_capture`` (the seam's
    ``result.ok`` branch is bypassed and ``main`` has no handler, so this
    returns an exception instead of exit 1)."""
    from tortoise import __main__ as tortoise_main

    def boom(src, dst, *args, **kwargs):
        raise PermissionError(1, "Operation not permitted", str(dst))

    monkeypatch.setattr(capture_install.os, "replace", boom)
    args = type("Args", (), {"harness": "claude", "dir": str(tmp_path),
                             "dry_run": False})()

    rc = tortoise_main._install_capture_seam(args, install_capture)

    captured = capsys.readouterr()
    assert rc == 1, f"a failed install exited {rc}"
    assert "Capture install FAILED" in captured.err, captured.err
    assert "install failed" in captured.err, captured.err
    assert not (tmp_path / ".claude" / "settings.json").exists()


def test_claude_install_refuses_an_in_root_symlinked_hooks_directory(tmp_path):
    """A hooks DIRECTORY symlinked to an in-root directory is refused — the
    stated carve-out is for the leaf only.

    Mutation: allow any in-root symlink (``_symlink_escape`` returns "" for an
    intermediate component) — the install writes through the symlink and exits
    0, while ``hook_install.detect_install`` reports ``symlinked-install`` and
    ``upgrade_install`` refuses the very tree the installer just claimed to
    have installed.  This pins the two surfaces together."""
    root = tmp_path / "proj"
    real = root / "real-hooks"
    real.mkdir(parents=True)
    (root / ".claude").mkdir()
    (root / ".claude" / "hooks").symlink_to(real, target_is_directory=True)

    res = install_capture("claude", root=root)

    assert not res.ok, "a symlinked hooks dir was reported as installed"
    assert "Refusing" in res.error
    assert "symlink" in res.error
    # Nothing was written THROUGH the symlink — no half-install in the target.
    assert list(real.iterdir()) == [], "hooks were written through the symlink"
    assert not (root / ".claude" / "settings.json").exists()
    # ...and the drift detector agrees this is not an install (upgrade refuses
    # symlinked installs), so refusing cannot mask a state status calls clean.
    findings = hook_install.detect_install(root, "claude")
    assert any(f.kind == "symlinked-install" for f in findings), findings
    assert hook_install.upgrade_install(root, "claude").refused is not None


def test_unknown_harness_is_refused(tmp_path):
    """Mutation: return an empty successful result for an unknown harness.

    ``cursor`` used to be the unknown-harness stand-in; it is a real seam now
    (#3819), so this uses a harness that genuinely has no capture seam.
    """
    res = install_capture("vim", root=tmp_path)

    assert not res.ok
    assert "no capture seam" in res.error


# ── pi: the artifact ────────────────────────────────────────────────────


def test_pi_install_copies_the_extension_into_the_temp_home(home):
    """Mutation: install to the wrong filename / skip the copy."""
    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert res.changed
    dst = home / ".pi" / "agent" / "extensions" / capture_install.PI_EXTENSION_NAME
    assert dst.is_file()
    assert dst.read_bytes() == _PI, "the installed extension is not the shipped artifact"


def test_pi_install_disables_a_legacy_symlink_without_touching_its_target(home):
    """#3713 collision guard, non-destructive leg.

    Mutation: `os.remove(legacy.resolve())` / `shutil.rmtree` instead of
    `unlink()` — the agent-infra checkout the symlink points at is destroyed."""
    checkout = home / "agent-infra" / "extensions" / "tortoise-capture"
    checkout.mkdir(parents=True)
    (checkout / "index.ts").write_text("// legacy producer\n")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    (ext_dir / "tortoise-capture").symlink_to(checkout, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert not (ext_dir / "tortoise-capture").is_symlink(), "legacy symlink survived"
    assert (checkout / "index.ts").read_text() == "// legacy producer\n", (
        "the symlink TARGET was deleted — the guard must only unlink the link")
    assert (ext_dir / capture_install.PI_EXTENSION_NAME).read_bytes() == _PI


def test_pi_install_disables_a_legacy_directory_non_destructively(home):
    """A real ``tortoise-capture/`` directory is RENAMED, never deleted — its
    files must survive under the dot-prefixed name, and the ENTRY POINT inside
    it is retired too (the dot prefix alone retires nothing: Pi's loader has no
    dotfile filter, so ``.tortoise-capture.disabled/index.ts`` is still LOADED).

    Mutation: `shutil.rmtree(legacy)` (the user's files are gone)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / "tortoise-capture"
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// legacy producer\n")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert not legacy.exists()
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    # #14342: the rename alone does NOT retire it. Pi's loader applies no
    # dot-prefix filter and resolves EVERY subdirectory through its
    # `index.ts`/`index.js`, so `.tortoise-capture.disabled/index.ts` was still
    # loaded — the guard left both producers registered. The entry point is
    # retired inside the preserved directory.
    assert (disabled / "index.ts.disabled").read_text() == "// legacy producer\n", (
        "the legacy extension's files were not preserved")
    assert not (disabled / "index.ts").exists(), (
        "the legacy directory was moved aside but its entry point still loads")
    assert _registered_producers(ext_dir) == [
        capture_install.PI_EXTENSION_NAME], _registered_producers(ext_dir)
    assert (ext_dir / capture_install.PI_EXTENSION_NAME).read_bytes() == _PI


def test_pi_install_retires_a_legacy_directory_an_older_install_renamed(home):
    """THE UPGRADE PATH (#14342 review round 2, finding 1).

    A box that already ran the PRE-fix installer has ``tortoise-capture/``
    GONE and ``.tortoise-capture.disabled/`` present — the rename already
    happened, and nothing renamed it again. The entry-point retirement used to
    live INSIDE the rename branch, so on that shape it never ran: the install
    retired the second producer, exited 0 and reported the duplication
    removed, while the loader kept registering
    ``.tortoise-capture.disabled/index.ts`` (``discoverExtensionsInDir`` has
    no dot-prefix filter). Two producers, a receipt saying one.

    Mutation: drop the ``legacy_retirable`` block in ``_install_pi`` — the dot
    directory stays LOADED and two producers come back."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    already = ext_dir / capture_install.PI_DISABLED_DIRNAME
    already.mkdir(parents=True)
    body = "// legacy producer an older install renamed aside\n"
    (already / "index.ts").write_text(body)
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).write_text(
        "// the other producer\n")
    assert not (ext_dir / capture_install.LEGACY_PI_DIRNAME).exists(), (
        "fixture defect: this must be the UPGRADE shape, where the original "
        "name is already gone")
    assert set(_registered_producers(ext_dir)) == {
        capture_install.PI_SECOND_PRODUCER_NAME,
        f"{capture_install.PI_DISABLED_DIRNAME}/index.ts",
    }, (
        "fixture defect: this is the two-producer state the guard exists to "
        f"remove — got {_registered_producers(ext_dir)}")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert (already / "index.ts.disabled").read_text() == body, (
        "the entry point was not retired, or its bytes were lost")
    assert not (already / "index.ts").exists()
    producers = _registered_producers(ext_dir)
    assert producers == [capture_install.PI_EXTENSION_NAME], (
        f"a session would be captured by more than one producer: {producers}")

    # Healing is a ONE-OFF: a re-run finds nothing to retire and reports no
    # change (a guard that re-renames forever is the legacy guard's own bug).
    second = install_capture("pi", home=home)
    assert second.ok, second.error
    assert second.changed is False, f"re-run reported changes: {second.actions}"
    assert second.actions == (), second.actions


def test_pi_install_is_a_clean_no_op_on_rerun(home):
    """Mutation: drop the `_is_regular_unchanged` guard (the mtime moves) — or
    re-run the legacy guard unconditionally (a second rename would raise)."""
    install_capture("pi", home=home)
    dst = home / ".pi" / "agent" / "extensions" / capture_install.PI_EXTENSION_NAME
    before = dst.stat().st_mtime_ns

    second = install_capture("pi", home=home)

    assert second.ok, second.error
    assert second.changed is False, f"second run reported changes: {second.actions}"
    assert second.actions == ()
    assert dst.stat().st_mtime_ns == before, "a re-run rewrote the extension"


def test_pi_install_fails_loudly_when_the_extensions_path_is_a_file(home):
    """An install into a home whose extensions path is a FILE must not report
    success (Pi then captures nothing, silently).

    As with the claude case above, the guard carrying the signal is
    ``_preflight_probe``'s ``is_dir`` refusal, not the ``mkdir`` OSError.

    Mutation: neutralize ``_preflight_probe``'s ``is_dir`` refusal — the
    refusal falls through to ``_preflight_writable``'s ``mkdir``
    ``FileExistsError`` ("cannot create …") and ``"not a directory"`` REDs.
    Swallowing the ``mkdir`` ``OSError`` does NOT RED this test (#4001 R29)."""
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "extensions").write_text("")

    res = install_capture("pi", home=home)

    assert not res.ok, "an impossible install reported success"
    assert "not a directory" in res.error


def test_pi_install_refuses_a_foreign_extension_and_keeps_it(home):
    """A differing, non-Tortoise ``tortoise-capture.ts`` at the destination
    is refused (nothing written) instead of silently replaced.

    Mutation: drop the ``_foreign_install_refusal`` preflight — a user's own
    same-named extension is overwritten and the install reports success."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    foreign = ext_dir / "tortoise-capture.ts"
    foreign.write_text("// someone else's extension\nexport default 1\n")

    res = install_capture("pi", home=home)

    assert not res.ok, "a foreign extension was silently replaced"
    assert "does not look like a Tortoise artifact" in res.error, res.error
    assert foreign.read_text() == (
        "// someone else's extension\nexport default 1\n")
    assert not (ext_dir / "tortoise-capture.ts.bak").exists()


def test_pi_install_backs_up_a_stale_extension(home):
    """A differing copy that IS the Tortoise extension is preserved as
    ``<name>.bak`` before the shipped bytes replace it.

    Mutation: remove the backup write — the stale extension is destroyed."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    stale = _PI + b"\n// locally edited - still ours (tortoise session)\n"
    (ext_dir / "tortoise-capture.ts").write_bytes(stale)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    backup = ext_dir / "tortoise-capture.ts.bak"
    assert backup.exists(), res.actions
    assert backup.read_bytes() == stale, "the differing copy was not preserved"
    assert (ext_dir / "tortoise-capture.ts").read_bytes() == _PI


def test_pi_install_fails_loudly_when_a_legacy_disable_would_destroy_state(home):
    """Both the legacy entry AND its disabled name exist → refuse loudly
    rather than clobber or silently leave two producers registered.

    Mutation: `legacy.rename(disabled)` unconditionally (the existing disabled
    tree is destroyed / the rename raises a bare traceback)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    (ext_dir / "tortoise-capture").mkdir(parents=True)
    (ext_dir / capture_install.PI_DISABLED_DIRNAME).mkdir(parents=True)
    (ext_dir / capture_install.PI_DISABLED_DIRNAME / "keep.ts").write_text("keep\n")

    res = install_capture("pi", home=home)

    assert not res.ok
    assert "already exists" in res.error
    assert (ext_dir / capture_install.PI_DISABLED_DIRNAME / "keep.ts").exists()


def test_pi_install_disables_the_second_capture_producer_non_destructively(home):
    """#3512 — agent-infra's ``reflect-hook.ts`` is a SECOND producer: it writes
    one record per quit session into ``~/.tortoise/session-events/`` on top of
    this seam's per-turn spool, so left registered every session is stored and
    filed twice. Installing this seam must leave ONE producer, and must do it
    without destroying the other's bytes.

    Mutation: drop the ``_disable_pi_second_producer`` call from ``_install_pi``
    (both producers stay registered — the install reports success over the
    duplication), or ``unlink()`` the file (the user's copy is gone)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    original = "// agent-infra reflect-hook — the other producer\nexport default 1\n"
    producer.write_text(original)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert not producer.exists(), (
        "the second capture producer is still registered: every session would "
        "be written to both ~/.tortoise/capture-spool and "
        "~/.tortoise/session-events")
    disabled = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    assert disabled.read_text() == original, (
        "the second producer's bytes were not preserved by the disable")
    assert any("second capture producer" in a for a in res.actions), res.actions
    assert (ext_dir / capture_install.PI_EXTENSION_NAME).read_bytes() == _PI

    # A re-run finds nothing to disable and is a clean no-op — otherwise every
    # install would report a change forever (the legacy guard's own lesson).
    second = install_capture("pi", home=home)
    assert second.ok, second.error
    assert second.changed is False, f"re-run reported changes: {second.actions}"
    assert second.actions == ()


def test_pi_install_refuses_when_the_second_producer_and_its_disabled_name_both_exist(
        home):
    """Both ``reflect-hook.ts`` and ``reflect-hook.ts.disabled`` present → the
    rename would clobber a file (or raise), and doing nothing silently leaves
    two registered producers. Refuse loudly, exactly like the legacy guard, and
    touch neither.

    Mutation: ``active.rename(disabled)`` unconditionally."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    active = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    active.write_text("// live producer\n")
    kept = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    kept.write_text("// keep me\n")

    res = install_capture("pi", home=home)

    assert not res.ok
    assert "already exists" in res.error, res.error
    assert "captured twice" in res.error, res.error
    assert kept.read_text() == "// keep me\n"
    assert active.read_text() == "// live producer\n", (
        "a refused install moved the producer anyway")


def test_pi_install_never_disables_the_second_producer_before_the_seam_is_verified(
        home, monkeypatch):
    """ORDERING IS THE SAFETY PROPERTY: disabling the other producer before the
    replacement is verified in place can leave a box with NO producer at all —
    capture silently stops, which is strictly worse than the duplication.

    Mutation: move the ``_disable_pi_second_producer`` call above the
    ``assert_seam_target`` block."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.write_text("// live producer\n")
    # The seam write does not land — the install must fail (it cannot verify).
    monkeypatch.setattr(capture_install, "_atomic_bytes",
                        lambda dst, data, mode: None)

    res = install_capture("pi", home=home)

    assert not res.ok
    assert producer.read_text() == "// live producer\n", (
        "the only working producer was disabled by an install that then failed "
        "— this box now captures nothing")
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists()


def test_pi_install_dry_run_names_the_second_producer_without_touching_it(home):
    """A dry run reports the rename it would do and mutates nothing.

    Mutation: put the disable outside the ``dry_run`` branch (a `--dry-run`
    silently changes what the box captures)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.write_text("// live producer\n")

    res = install_capture("pi", home=home, dry_run=True)

    assert res.ok, res.error
    assert producer.read_text() == "// live producer\n"
    assert any(a.startswith("[dry-run] would retire")
               and "reflect-hook" in a for a in res.actions), res.actions


def test_pi_install_dry_run_names_the_legacy_retirement_on_the_fresh_directory_shape(
        home):
    """On the FRESH legacy-directory shape the real run renames the directory
    aside **and then** retires the entry point inside it — two actions, and the
    second is the one that actually stops the producer. The dry run read the
    disabled name from DISK, where it does not exist yet, so it reported the
    rename only and omitted the step that matters (#14342 review round 8,
    finding 3).

    Mutation: read `legacy_disabled` under `--dry-run` (the retirement line
    disappears from the plan while the real run still performs it)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// legacy producer\n")

    dry = install_capture("pi", home=home, dry_run=True)

    assert dry.ok, dry.error
    # Nothing was touched...
    assert (legacy / "index.ts").read_text() == "// legacy producer\n"
    assert not (ext_dir / capture_install.PI_DISABLED_DIRNAME).exists()
    # ...but BOTH steps the real run performs are named.
    assert any("[dry-run] would rename" in a for a in dry.actions), dry.actions
    assert any("[dry-run] would retire" in a
               and "entry point inside" in a for a in dry.actions), dry.actions

    real = install_capture("pi", home=home)
    assert real.ok, real.error
    assert any("renamed" in a for a in real.actions), real.actions
    assert any("retired the legacy extension's entry point inside" in a
               for a in real.actions), real.actions


def test_retire_pi_entry_refuses_to_overwrite_a_preserved_symlink_copy(home):
    """The symlink branch renames the LINK, and `Path.rename` OVERWRITES on
    POSIX — so a retired copy already sitting at the produced name is destroyed
    silently, unlike the directory branch and the second producer's collision
    arm, which both refuse. Silent byte loss inside an install that can still
    report success (#14342 review round 8, finding 1, second facet).

    Mutation: drop the `lexists(produced)` guard — the preserved bytes are
    replaced by the link."""
    ext_dir = home / "extensions"
    ext_dir.mkdir()
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// legacy producer\n")
    link = ext_dir / "tortoise-capture"
    link.symlink_to(target, target_is_directory=True)
    kept = ext_dir / "tortoise-capture.disabled"
    kept.write_text("// DO NOT LOSE ME\n")

    error = capture_install._retire_pi_entry(link)

    assert error and "already exists" in error, error
    assert kept.read_text() == "// DO NOT LOSE ME\n", (
        "the preserved copy was overwritten by the rename")
    assert link.is_symlink(), "the refused retirement still mutated the link"


def test_pi_install_refuses_a_loaded_legacy_entry_point_behind_a_symlink(home):
    """A SYMLINK at ``.tortoise-capture.disabled`` pointing at a directory with
    ``index.ts`` is a legacy producer Pi STILL loads.

    `_retire_pi_entry` renamed the LINK to ``….disabled.disabled``, which
    `discoverExtensionsInDir` still resolves through
    `resolveExtensionEntries` (a symlinked subdirectory is a subdirectory),
    while the post-retirement assertion read the path the rename started FROM —
    gone, so "not loadable" — and the install reported "retired the legacy
    extension's entry point" over two live producers: the exact false PASS this
    PR exists to remove (#14342 round 8, finding 1).

    The refusal is also STICKY: it refuses before mutating anything, so the
    natural response to a failed install (re-run) reads the same shape and
    refuses again instead of going green over two producers.

    Mutation: assert on the vacated path (or drop the shape check) — run 1
    reports ok; rename-then-assert-a-produced-path — run 2 reports ok."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    body = "// legacy producer, checked out elsewhere\n"
    (target / "index.ts").write_text(body)
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    first = install_capture("pi", home=home)

    assert not first.ok, first.actions
    assert "SYMLINK" in (first.error or ""), first.error
    # Non-destructive: the link and the checkout it points at are untouched.
    assert disabled.is_symlink()
    assert (target / "index.ts").read_text() == body

    second = install_capture("pi", home=home)

    assert not second.ok, second.actions
    assert "SYMLINK" in (second.error or ""), second.error
    assert disabled.is_symlink()


def test_pi_install_does_not_claim_an_install_the_noop_run_skipped(home):
    """A REAL run whose seam is already current writes NOTHING (the byte
    guard skips the copy), then reaches the legacy-symlink refusal — and used
    to report "The capture seam at … WAS installed" beside its own
    ``actions=()`` and ``changed_artifacts=()``.

    That is the #10241 report shape on the REAL plane, and it is ordinary, not
    exotic: every box that has run ``tortoise install pi`` before is in it. The
    sentence is now keyed on the write, not on the mode (#14342 round 13).

    Mutation: key the branch on ``dry_run`` alone (the pre-fix code) — this row
    REDs on "WAS installed"."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    seeded = install_capture("pi", home=home)
    assert seeded.ok, seeded.error
    assert capture_install.PI_EXTENSION_NAME in seeded.changed_artifacts, (
        "the seeding run was expected to WRITE the seam — the row's whole "
        f"premise is that run 2 skips that copy: {seeded.changed_artifacts}")

    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// legacy producer, elsewhere\n")
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    error = res.error or ""
    assert not res.ok, res.actions
    assert res.changed_artifacts == (), res.changed_artifacts
    assert res.actions == (), res.actions
    assert "WAS installed" not in error, (
        f"a no-op run claimed it installed the seam: {error!r}")
    assert "ALREADY in place" in error, error


def test_pi_install_second_producer_refusal_does_not_claim_an_install_it_skipped(
        home):
    """The `wrote=False` branch on the SECOND producer's plane: a re-run on a
    box whose seam is already current skips the copy, then refuses on a retired
    name that still loads — and used to point at "the actions above" when the
    same InstallResult carries no actions at all.

    This is the pin for the `seam_written=` argument and the helper's `wrote=False`
    branch: without it, reverting either leaves the whole suite green (#14342
    round 14)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    seeded = install_capture("pi", home=home)
    assert seeded.ok, seeded.error
    assert capture_install.PI_EXTENSION_NAME in seeded.changed_artifacts, (
        "the seeding run was expected to WRITE the seam — the row's whole "
        f"premise is that run 2 skips that copy: {seeded.changed_artifacts}")

    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// the other producer, elsewhere\n")
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    error = res.error or ""
    assert not res.ok, res.actions
    assert res.actions == (), res.actions
    assert res.changed_artifacts == (), res.changed_artifacts
    assert "see the actions above" not in error, (
        f"a no-op run pointed at action lines it does not have: {error!r}")
    assert "ALREADY in place" in error, error


#: The names Pi's loader would REGISTER from ``~/.pi/agent/extensions``.
#: ``dist/core/extensions/loader.js``: a direct entry loads iff its name ENDS
#: WITH ``.ts`` / ``.js`` (``isExtensionFile``); **every** subdirectory is
#: resolved through ``resolveExtensionEntries`` (``package.json``
#: ``pi.extensions``, else ``index.ts`` / ``index.js``) — and there is NO
#: dot-prefix filter in ``discoverExtensionsInDir``. That absence is the whole
#: point of enumerating through this helper rather than an exact path: the
#: #3713 guard renamed a legacy directory to a dot-prefixed name and Pi kept
#: loading it (#14342).
_PRODUCER_STEMS = ("tortoise-capture", "reflect-hook")


def _registered_producers(ext_dir: Path) -> list[str]:
    """Every entry Pi would LOAD that is one of the capture producers.

    The RULE, not the exact path, and not a name-prefix guess: a
    ``.bak.ts`` / ``.disabled.js`` / ``.dot-dir/index.ts`` variant is loaded
    one level down from the name an exact-path test looks at (agent-infra
    tracked a version of that as #2147 for a different stem).

    ⛔ THE MANIFEST BRANCH IS PART OF THE RULE (#14342 round 17, finding 3).
    This helper used to check only ``index.ts`` / ``index.js`` while its own
    docstring stated the full rule, so a directory declaring
    ``pi.extensions`` (with the named file present) read as ``[]`` here and
    ``True`` in ``capture_install._pi_entry_is_loadable`` — two oracles that
    disagree, which is exactly how a one-producer assertion over such a shape
    becomes a silent false PASS. The reader is the MODULE's, not a third
    transcription: ``_pi_manifest_entries`` is the same function the refusal
    used, so a rule change reaches both.

    Modelling matches ``_pi_entry_is_loadable`` exactly, including the
    fall-through: an UNREADABLE manifest is Pi's `catch { return null }`, so it
    is NOT a registration and the index files are consulted instead.

    ⛔ AND IT TESTS THE DIRENT, BUT NOT BY SKIPPING THE TARGET (#14342 round 19,
    finding 1 — the round-18 attempt was MEASURED WRONG). A previous cut skipped
    every `*.ts`-named link to a directory on the theory that Pi "attempts it as
    a file and fails". Executed against real Pi
    (`discoverAndLoadExtensions`, `pi-coding-agent` 1.2.0) that is false:

    | ``reflect-hook.ts`` → dir containing …    | Pi registers it? |
    |---|---|
    | ``index.ts``                              | **YES** |
    | ``package.json`` with ``main``            | **YES** |
    | ``package.json`` with only ``pi.extensions`` | no |
    | nothing                                    | no |

    Pi pushes the path (``isFile() || isSymbolicLink()``) and then resolves the
    directory by NODE resolution (``main``, else ``index.ts``/``index.js``) —
    the npm-manifest path, NOT ``resolveExtensionEntries``. An instrument that
    under-counts is LENIENT, which is the false-PASS direction, so this oracle
    must never be stricter than Pi. It models both halves — ``main`` and the
    index names — and it does NOT take the ``pi.extensions`` branch for a
    suffix-named link, which is exactly where it agrees with Pi.
    """
    found: list[str] = []
    for entry in ext_dir.iterdir():
        suffix_ok = entry.name.endswith((".ts", ".js"))
        if entry.is_dir():
            # ⛔ CONSERVATIVE, NEVER A MODEL OF NODE (#14342 round 21). Hand-
            # modelling node's resolution for a suffix-named symlink produced a
            # NEW UNDER-COUNT each time — and an under-count is the false-PASS
            # direction, where the one-producer assertion passes while real Pi
            # registers two. So this oracle mirrors
            # `capture_install._pi_entry_is_loadable`: a suffix-named link to a
            # NON-EMPTY directory counts (as `name/*`), an empty one does not.
            # Over-counting only ever produces a spurious red.
            if entry.is_symlink() and suffix_ok:
                if any(True for _ in entry.iterdir()):
                    found.append(f"{entry.name}/*")
                continue
            entries, unreadable = capture_install._pi_manifest_entries(entry)
            if not unreadable and entries:
                resolved = [name for name in entries
                            if (entry / name).exists()]
                if resolved:
                    found.extend(f"{entry.name}/{name}" for name in resolved)
                    continue
            for index in ("index.ts", "index.js"):
                # `exists`, not `is_file` — Pi uses `fs.existsSync`, and a
                # DIRECTORY named `index.ts` is a producer it registers.
                if (entry / index).exists():
                    found.append(f"{entry.name}/{index}")
        elif suffix_ok:
            found.append(entry.name)
    # `lstrip(".")` because a dot-prefixed directory is still LOADED — the
    # stem match must not be defeated by the dot a guard adds.
    return [f for f in found
            if any(f.split("/")[0].lstrip(".").startswith(stem)
                   for stem in _PRODUCER_STEMS)]


def test_pi_install_leaves_exactly_one_registered_capture_producer(home):
    """THE INVARIANT the whole guard exists for: after an install, a session is
    captured ONCE. Read through the loader's own rule rather than an exact
    path, so a suffixed variant of the producer cannot pass the test while Pi
    still loads it.

    Mutation: drop the second-producer guard (two entries come back), or rename
    to ``reflect-hook.disabled.ts`` — a name the loader DOES load, which the
    exact-path assertion in the sibling test would not catch."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    (ext_dir / "tortoise-capture").mkdir(parents=True)
    (ext_dir / "tortoise-capture" / "index.ts").write_text("// legacy producer\n")
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).write_text(
        "// agent-infra producer\n")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    producers = _registered_producers(ext_dir)
    assert producers == [capture_install.PI_EXTENSION_NAME], (
        f"a session would be captured by more than one producer: {producers}")


def test_pi_install_re_asserts_a_farm_recreated_identical_second_producer(home):
    """The farm RE-MATERIALIZES ``reflect-hook.ts`` from agent-infra's
    ``manifest.json``, so "both names present" is the steady state, not an
    accident. A re-created copy whose bytes are IDENTICAL to the retired one
    must be re-asserted (the bytes already survive at the retired path, so
    nothing is destroyed) — otherwise every farm sync turns the product's own
    install into a hard failure while the duplication stays live.

    Mutation: refuse unconditionally when the retired name exists (the install
    is permanently red on the boxes the guard targets)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    body = "// agent-infra producer\nexport default 1\n"
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.write_text(body)
    recreated = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    recreated.write_text(body)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert not recreated.exists(), "the re-created duplicate is still registered"
    assert retired.read_text() == body, "the preserved bytes were lost"
    assert any("re-asserted" in a for a in res.actions), res.actions
    assert _registered_producers(ext_dir) == [
        capture_install.PI_EXTENSION_NAME]


def test_pi_install_dry_run_re_assert_mutates_nothing(home):
    """The RE-ASSERT arm is the one path in this module that DELETES a live
    producer, so its ``dry_run`` gate is the only thing between a preview and a
    deleted capture producer. Every other refusal here is evaluated outside
    ``if not dry_run`` by construction; this unlink cannot be, so it needs its
    own proof rather than the argument that the surrounding code is careful
    (#14695 review round 1, P2 — measured: deleting the ``if dry_run:`` return
    made a ``--dry-run`` unlink the live producer, and the whole suite stayed
    green at 291 passed).

    No other test reaches this shape: the plain dry-run test exercises
    ``active`` with NO ``retired`` copy present, which returns at an earlier
    arm, so it never exercises this gate.

    Mutation: delete the ``if dry_run: return ...`` above ``active.unlink()``
    (a preview silently changes what the box captures)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    body = "// agent-infra producer\nexport default 1\n"
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.write_text(body)
    recreated = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    recreated.write_text(body)

    res = install_capture("pi", home=home, dry_run=True)

    assert res.ok, res.error
    # Nothing was touched: the live producer still exists and the preserved
    # bytes are intact.
    assert recreated.read_text() == body, "a dry run removed the live producer"
    assert retired.read_text() == body, "a dry run lost the preserved bytes"
    assert res.changed_artifacts == (), res.changed_artifacts
    # ...but the step the real run performs is named.
    assert any("[dry-run] would re-assert" in a for a in res.actions), res.actions

    # And the real run on the SAME shape does perform it, so the preview is not
    # a different story from what happens.
    real = install_capture("pi", home=home)
    assert real.ok, real.error
    assert not recreated.exists(), "the re-created duplicate is still registered"
    assert any("re-asserted" in a for a in real.actions), real.actions


def test_pi_install_refuses_a_symlinked_preservation_target(home):
    """The re-assert path deletes the live copy, so the PRESERVATION TARGET must
    be a real, distinct file. `_sha256_file` follows symlinks: a `retired` that
    is a LINK TO the live file yields two equal digests read from ONE file, and
    unlinking the live copy then destroys the only copy while the receipt says
    the bytes were preserved (#14342 review round 2, measured).

    Mutation: drop the `is_symlink()` / `is_file()` guard on `retired` — the
    install reports ok over deleted bytes.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    body = "// the producer\nexport default 1\n"
    live = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    live.write_text(body)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(live)

    res = install_capture("pi", home=home)

    assert not res.ok, res.actions
    assert "not a regular file" in res.error, res.error
    assert live.read_text() == body, "the only copy of the producer was deleted"
    assert retired.is_symlink(), "the preservation target was rewritten"


def test_pi_install_does_not_claim_a_byte_comparison_it_did_not_run(home):
    """A DIRECTORY producer beside a regular FILE at the retired name: both
    paths exist, neither is touched, and the install refuses — but there is no
    digest of the directory's entry point to compare against, so the receipt
    must not say the retired copy "holds DIFFERENT bytes".

    That sentence reports a comparison the code cannot support: the branch
    fires on ``live_digest is None``, which is the ABSENCE of a comparison, and
    the pre-fix text invented the evidence for its own refusal. A receipt that
    fabricates the measurement behind it is the class this module refuses
    elsewhere for an unreadable seam (#14342 round 15, note 4).

    Mutation: key the sentence on the branch CONDITION alone (``live_digest is
    None or live_digest != retired_digest`` → "holds DIFFERENT bytes") — this
    row REDs on the claimed comparison, on a shape whose remedy is unchanged."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    active = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    active.mkdir(parents=True)
    body = "// a producer shipped as a directory\n"
    (active / "index.ts").write_text(body)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    kept = "// the copy we retired, as a regular FILE\n"
    retired.write_text(kept)

    res = install_capture("pi", home=home)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "DIFFERENT bytes" not in error, (
        f"the receipt claimed a byte comparison that never ran: {error!r}")
    assert "NOT compared" in error, error
    assert "is a directory" in error, error
    # The refusal still names the consequence and the remedy, so saying LESS
    # about the comparison does not make it less actionable.
    assert "captured twice" in error, error
    assert "move one" in error.lower(), error
    # Non-destructive, and the duplication is still reported honestly: BOTH
    # paths survive, so the box really does still have two producers.
    assert (active / "index.ts").read_text() == body
    assert retired.read_text() == kept
    assert capture_install.PI_EXTENSION_NAME in _registered_producers(ext_dir)


def test_pi_install_does_not_claim_two_producers_it_could_not_verify(home):
    """An UNREADABLE `package.json` is the one refusal that fires because the
    reader could not MEASURE — and the receipt used to state the fail-closed
    guess as a fact: "TWO producers are registered".

    The reader that produced the refusal (`_pi_manifest_entries`) returned a
    reason, not an answer, so no code path here established that the second
    producer registers at all. Measured on disk: this shape carries no
    `index.ts`, real Pi's `readPiManifest` catches the unreadable file and falls
    through to an index that does not exist, so exactly ONE producer is
    registered while the receipt claimed two (#14342 round 16, finding 1).

    Mutation: word the unverified arm with the measured sentence (drop the
    `_pi_retirement_unverifiable` call, always `unverified=False`) — this row
    REDs on the false claim while the remedy stays intact.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    # A DIRECTORY producer with an unreadable manifest and NO index.ts.
    active = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    active.mkdir(parents=True)
    (active / "main.ts").write_text("// declared by the manifest\n")
    manifest = active / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    os.chmod(manifest, 0o000)
    try:
        res = install_capture("pi", home=home)
        # The dry run must not claim a measurement either, and must not claim a
        # write: same predicate, subjunctive mood.
        dry = install_capture("pi", home=home, dry_run=True)
        # ⛔ MEASURE THE DISK WHILE THE MANIFEST IS STILL UNREADABLE — that is the
        # state the receipt describes. Restoring the mode first would let the
        # oracle see a READABLE manifest naming an existing `main.ts`, which real
        # Pi DOES register (a stronger, different shape — and one where the
        # receipt's "could not be VERIFIED" would no longer be the right
        # sentence either).
        registered = _registered_producers(ext_dir)
    finally:
        os.chmod(manifest, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "could not be VERIFIED" in error, error
    # ⛔ CAPITALISED AT THE SENTENCE BOUNDARY (#14342 round 18, finding 2): every
    # call site splices this after ". ", so a lower-case subject emitted
    # "… by hand. the second producer could not be VERIFIED …".
    assert "The second producer could not be VERIFIED" in error, error
    assert "producers are registered" not in error.lower(), error
    assert "producers would stay registered" not in error.lower(), error
    # The remedy and the consequence survive, so saying LESS is not less useful.
    assert "captured twice" in error, error
    assert "by hand" in error, error
    # …and the doubled period the interpolated message produced is gone.
    assert "hand.. " not in error, error

    # The disk agrees with the weaker sentence: ONE producer is registered.
    assert registered == [capture_install.PI_EXTENSION_NAME], (
        f"the shape must carry exactly one registered producer while its "
        f"manifest is unreadable — that is the premise of the assertion "
        f"above; got {registered}")
    # Non-destructive: the unreadable producer is untouched.
    assert (active / "main.ts").read_text() == "// declared by the manifest\n"

    dry_error = dry.error or ""
    assert not dry.ok, dry.actions
    assert "could not be VERIFIED" in dry_error, dry_error
    assert "producers are registered" not in dry_error.lower(), dry_error
    assert dry.changed_artifacts == (), dry.changed_artifacts


def test_legacy_install_does_not_claim_two_producers_it_could_not_verify(home):
    """The legacy directory's sibling arm of the same class (#14342 round 16,
    finding 1): `{…} could not be retired ({unreadable}), so both producers stay
    registered` reports a registration on the branch that could not read it.

    Mutation: same as its sibling — always pass `unverified=False`, and this row
    REDs on "both producers are registered" for a tree where the real loader
    registers only the seam.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    legacy.mkdir(parents=True)
    (legacy / "main.ts").write_text("// declared by the manifest\n")
    manifest = legacy / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    os.chmod(manifest, 0o000)
    try:
        res = install_capture("pi", home=home)
        # Measured while unreadable, for the same reason as the sibling row.
        registered = _registered_producers(ext_dir)
    finally:
        # ⛔ THE REAL RUN RENAMES THE DIRECTORY FIRST, then retires inside it, so
        # the unreadable manifest is no longer at the source path afterwards.
        # Restore whichever of the two the run landed on, or the fixture's temp
        # tree keeps a mode-000 file that pytest cannot clean up.
        for candidate in (manifest,
                          ext_dir / capture_install.PI_DISABLED_DIRNAME
                          / "package.json"):
            if candidate.exists():
                os.chmod(candidate, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "could not be VERIFIED" in error, error
    assert "The legacy capture extension could not be VERIFIED" in error, error
    # ⛔ THE FALSE CLAIM: neither measured sentence may appear (case-insensitive,
    # since the clause is capitalised).
    assert "producers are registered" not in error.lower(), error
    assert "producers stay registered" not in error.lower(), error
    # ⛔ AND IT MUST NOT NAME A PRODUCER THIS RUN NEVER READ (#14342 round 17,
    # finding 2): the legacy block returns before `_disable_pi_second_producer`
    # runs, so on a legacy-only box `reflect-hook.ts` does not even exist.
    assert "second producer" not in error.lower(), error
    # The legacy remedy is the one that was already there.
    assert "by hand" in error, error
    assert "hand.. " not in error, error
    assert registered == [capture_install.PI_EXTENSION_NAME], (
        f"no index.ts and an unreadable manifest ⇒ the legacy directory "
        f"registers nothing, so the assertion above must match the disk; "
        f"got {registered}")


def test_a_guessed_loadability_is_not_reported_as_a_measured_one(home):
    """A RETIRED name that Pi's reader cannot read: `_pi_entry_is_loadable`
    answers True for it because it fails CLOSED, and the refusal used to report
    that guess as a measurement — "is still an extension Pi loads" plus an
    invented cause ("resolved through `resolveExtensionEntries` under ANY
    name") — over a shape where real Pi registers nothing (#14342 round 17,
    finding 1).

    Mutation: drop the `_pi_loadability_is_guessed` branch so both shapes share
    the measured sentence — this row REDs on the false claim.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.mkdir(parents=True)
    (retired / "main.ts").write_text("// declared by the manifest\n")
    manifest = retired / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    os.chmod(manifest, 0o000)
    try:
        res = install_capture("pi", home=home)
        registered = _registered_producers(ext_dir)
    finally:
        os.chmod(manifest, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "could not be VERIFIED" in error, error
    # ⛔ The measured sentence AND its invented cause must both be gone.
    assert "still an extension Pi loads" not in error, error
    assert "resolveExtensionEntries" not in error, error
    # The remedy and the consequence survive.
    assert "captured twice" in error, error
    assert "by hand" in error, error
    # …and the disk is what the weaker sentence describes: one producer.
    assert registered == [capture_install.PI_EXTENSION_NAME], (
        f"an unreadable manifest with no index registers nothing, so this "
        f"shape must carry exactly one producer; got {registered}")


def test_a_guessed_loadability_behind_a_symlink_is_not_reported_as_measured(home):
    """The legacy arm's sibling (#14342 round 17, finding 1): the SYMLINK-to-a-
    directory half of its sentence is measured, but "Pi resolves a symlinked
    subdirectory through its index file" presumes the target could be READ.
    With an unreadable `package.json` in the target, Pi's reader throws and
    falls through to a missing index — nothing registers — while the receipt
    named a cause and claimed two producers.

    `_pi_retirement_unverifiable` cannot answer this (it excludes symlinks), so
    the read must FOLLOW the link. Mutation: drop the `_guessed` branch — REDs.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    manifest = target / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    try:
        res = install_capture("pi", home=home)
        registered = _registered_producers(ext_dir)
    finally:
        os.chmod(manifest, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "COULD NOT be verified" in error, error
    # ⛔ The invented cause, and the measured two-producer claim, are gone.
    assert "index file under ANY suffixed name" not in error, error
    assert "producers stay registered" not in error.lower(), error
    assert "producers are registered" not in error.lower(), error
    # ⛔ AND SO IS THE COUNT ONE CLAUSE LATER: "this box now runs BOTH
    # producers" presumes exactly what the sentence just said it could not
    # verify, so the guessed branch must not assert it either.
    assert "runs BOTH producers" not in error, error
    assert "may run both producers" in error, error
    # ⛔ THE RECEIPT MUST ATTRIBUTE THE SEAM TO THIS RUN (#14342 round 19,
    # finding 4 — mutant C3_5 reworded this branch to the already-current
    # sentence and the whole suite stayed green).
    assert "WAS installed" in error, error
    assert "ALREADY in place" not in error, error
    # The link is untouched and the checkout it points at survives.
    assert disabled.is_symlink(), "the symlink was renamed or removed"
    assert (target / "main.ts").exists()
    assert registered == [capture_install.PI_EXTENSION_NAME], (
        f"the link's target registers nothing while its manifest is "
        f"unreadable; got {registered}")


def _legacy_symlink_with_unreadable_manifest(home):
    """Shared fixture: ``.tortoise-capture.disabled`` is a LINK to a directory
    whose ``package.json`` cannot be read, and which carries no index file.

    The shape matters: the link half is MEASURED (it is a symlink to a
    directory), the loadability half is a GUESS, and real Pi registers nothing.
    Returns ``(ext_dir, disabled, target, manifest)`` so a caller can restore the
    mode — pytest cannot clean a mode-000 file up on its own.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    # `exist_ok` because a caller may already have installed the seam, which
    # creates this directory (the already-current row does exactly that).
    ext_dir.mkdir(parents=True, exist_ok=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    manifest = target / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    return ext_dir, disabled, target, manifest


def test_legacy_symlink_dry_run_guessed_arm_is_subjunctive_and_unattributed(home):
    """The legacy arm's ``_guessed and dry_run`` branch (#14342 round 18,
    finding 3 — unpinned: the mutant that collapsed it survived the whole suite).

    A preview writes nothing, so it must say the box WOULD run both producers —
    not that it does — and it must still attribute the guess to the thing it
    could not read, not to the second producer it never looked at.

    Mutation: make the guessed dry-run branch fall through to the measured
    wording (`if _guessed and dry_run` -> `if dry_run`) — this row REDs.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir, _disabled, _target, manifest = (
        _legacy_symlink_with_unreadable_manifest(home))
    try:
        res = install_capture("pi", home=home, dry_run=True)
    finally:
        os.chmod(manifest, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "WOULD be installed" in error, error
    assert "WAS installed" not in error, (
        f"a dry run claimed the seam landed: {error!r}")
    assert "may run both producers" in error, error
    assert "runs BOTH producers" not in error, error
    assert "second producer" not in error.lower(), error
    assert res.changed_artifacts == (), res.changed_artifacts
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists(), (
        "a dry run wrote the seam")


def test_legacy_symlink_already_current_guessed_arm_says_may(home):
    """The legacy arm's real-run / seam-ALREADY-current ``_guessed`` branch
    (#14342 round 18, finding 3 — unpinned).

    On a second run the seam is current, so nothing was written; the receipt
    must attribute the state to that ("was ALREADY in place") rather than claim
    a write, and must keep the count a possibility because the manifest is
    unreadable.

    Mutation: collapse the innermost `if _guessed` to the measured wording —
    this row REDs on `runs BOTH producers`.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    # First run with NO legacy shape: the seam lands and is current afterwards.
    assert install_capture("pi", home=home).ok
    _ext_dir, _disabled, _target, manifest = (
        _legacy_symlink_with_unreadable_manifest(home))
    try:
        res = install_capture("pi", home=home)
    finally:
        os.chmod(manifest, 0o644)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "ALREADY in place" in error, error
    assert "WAS installed" not in error, (
        f"a run with a current seam claimed it installed one: {error!r}")
    assert "may run both producers" in error, error
    assert "runs BOTH producers" not in error, error
    assert "second producer" not in error.lower(), error


def test_legacy_symlink_measured_arm_names_the_manifest_branch_not_the_index(home):
    """The measured branch of the legacy symlink arm named a FILE the shape does
    not have (#14342 round 18, finding 1).

    With a READABLE ``package.json`` declaring an existing ``main.ts`` and no
    index file, Pi's ``resolveExtensionEntries`` takes the MANIFEST branch first
    (``loader.js:593-621``) and never falls back to the index — so "resolves a
    symlinked subdirectory through its index file" describes a file that is not
    there. The refusal and the two-producer measurement are right; only the
    stated mechanism was wrong.

    Mutation: revert to "through its index file" — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    (target / "package.json").write_text(
        '{"pi": {"extensions": ["main.ts"]}}')
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    error = res.error or ""
    assert not res.ok, res.actions
    # The measured branch: the entry really does register, so it says so.
    assert "BOTH producers" in error, error
    assert "could not be VERIFIED" not in error, error
    # …but the mechanism it names must be one the shape actually uses.
    assert "resolveExtensionEntries" in error, error
    assert "through its index file" not in error, (
        f"the receipt named the index-file branch for a manifest-declaring "
        f"shape: {error!r}")
    assert "package.json" in error, error

def test_legacy_symlink_measured_dry_run_says_would_not_does(home):
    """Branch 2 of the legacy arm's six-way conditional (#14342 round 18,
    finding 3 — the reviewer's M5 survived the whole suite).

    MEASURED (a readable manifest naming an existing entry) + ``--dry-run``: the
    receipt must say the box WOULD run both producers, and must not use the
    guessed "may" wording. Collapsing ``if _guessed and dry_run`` to
    ``if dry_run`` is behaviourally identical for every GUESSED case — this row
    is the only one that separates them, because it is the measured one.

    Mutation: `if _guessed and dry_run` -> `if dry_run` — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    (target / "package.json").write_text(
        '{"pi": {"extensions": ["main.ts"]}}')
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home, dry_run=True)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "WOULD be installed" in error, error
    assert "this box would run BOTH producers" in error, (
        f"a measured dry-run refusal must state the count, not hedge: {error!r}")
    assert "may run both producers" not in error, error
    assert res.changed_artifacts == (), res.changed_artifacts

def test_legacy_symlink_measured_already_current_says_both(home):
    """Branch 6: MEASURED + the seam is ALREADY current (#14342 round 18,
    finding 3). Nothing was written, so the receipt must say so, and the
    measured count must stay BOTH rather than hedge.

    Mutation: collapse the innermost `if _guessed` to the measured wording in
    the wrong direction (swap branches 5 and 6) — this row REDs.
    """
    assert install_capture("pi", home=home).ok
    ext_dir = home / ".pi" / "agent" / "extensions"
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    (target / "package.json").write_text(
        '{"pi": {"extensions": ["main.ts"]}}')
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    error = res.error or ""
    assert not res.ok, res.actions
    assert "ALREADY in place" in error, error
    assert "this box now runs BOTH producers" in error, (
        f"a measured, already-current refusal must state the count, not "
        f"hedge: {error!r}")
    assert "may run both producers" not in error, error

def test_install_refuses_a_main_resolving_js_producer_link(home):
    """THE ROUND-20 P1 (#14342): a `.js`-named SYMLINK to a directory whose
    ``package.json`` resolves via ``main``.

    MEASURED before the fix: ``install_capture("pi")`` returned ``ok=True`` and
    real Pi registered ``['reflect-hook.js', 'tortoise-capture.ts',
    'tortoise-volunteer.ts']`` — two live producers, GREEN. Two things had to be
    right for this to be caught: ``_pi_entry_is_loadable`` had to learn that node
    resolution honours ``main`` (it only modelled ``resolveExtensionEntries``),
    AND the ``PI_SECOND_PRODUCER_OTHER_NAMES`` sweep had to exist.

    Mutation: either half alone — restore the manifest-else-index-only dir
    branch, or drop the sweep — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    (target / "package.json").write_text('{"main": "hook.js"}')
    link = ext_dir / "reflect-hook.js"
    link.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)
    # ⛔ AND THE PREVIEW MUST NOT CLAIM THE WRITE IT NEVER MADE (#14342 round
    # 20, finding 3): the message opened with a hard-coded "the capture seam is
    # installed" beside a `changed_artifacts=()` and its own "WOULD be in place".
    dry = install_capture("pi", home=home, dry_run=True)

    assert not res.ok, (
        f"a main-resolving `reflect-hook.js` link was reported GREEN: "
        f"{res.actions}")
    assert "reflect-hook.js" in (res.error or ""), res.error
    assert not dry.ok, dry.actions
    assert "WOULD be in place" in (dry.error or ""), dry.error
    assert "seam is installed" not in (dry.error or ""), (
        f"a dry run claimed a write: {dry.error!r}")
    assert dry.changed_artifacts == (), dry.changed_artifacts
    # The link and its target survive; the installer displaces nothing here.
    assert link.is_symlink()
    assert (target / "hook.js").exists()


def test_a_main_resolving_ts_producer_link_is_retired_not_reported_green(home):
    """The .ts sibling, and WHY it is not the same case (#14342 round 20,
    finding 1 — checked, because the reviewer's report named both).

    `_retire_pi_entry` renames the LINK to `reflect-hook.ts.disabled`; that name
    is non-suffixed, so Pi resolves it through `resolveExtensionEntries`, which
    does not read `main`. MEASURED on the post-install tree with real Pi: it
    loads ONLY the seam. So the install is legitimately green, and this row pins
    the end state rather than the receipt.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    (target / "package.json").write_text('{"main": "hook.js"}')
    link = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    link.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert not os.path.lexists(link), "the live name was left in place"
    assert (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).is_symlink()
    # The safety property, through the oracle: ONE producer registers.
    assert _registered_producers(ext_dir) == [capture_install.PI_EXTENSION_NAME], (
        f"the retired name must be inert; got {_registered_producers(ext_dir)}")


def test_oracle_and_predicate_are_conservative_on_a_suffix_link(home):
    """A suffix-named SYMLINK to a NON-EMPTY directory counts; an empty one does
    not — one rule, for BOTH planes (#14342 round 21).

    Hand-modelling node's resolution for this shape produced a NEW UNDER-COUNT
    on three consecutive attempts (`main` absent -> index fallback; extensionless
    `main` -> `.js` appended; `main` -> a directory), and an under-count is the
    false-PASS direction: `test_pi_install_leaves_exactly_one_registered_capture_
    producer` passes while real Pi registers two. So neither plane models node
    any more. The predicate answers "may this register", and the oracle counts
    the producer. Over-counting costs a spurious red; that is the safe side.

    Mutation: make the predicate answer `False` for this shape (the round-20
    `main` branch) — this row REDs, and so do the two end-to-end P0 rows below.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    for name in (capture_install.PI_SECOND_PRODUCER_NAME, "reflect-hook.js"):
        target = home / "checkout" / f"t-{name}"
        target.mkdir(parents=True)
        (target / "hook.js").write_text("export default function () {}\n")
        (target / "package.json").write_text('{"main": "hook.js"}')
        link = ext_dir / name
        link.symlink_to(target, target_is_directory=True)

        assert capture_install._pi_entry_is_loadable(link) is True, (
            f"a non-empty target MAY register, so the predicate must not deny "
            f"it ({name})")
        assert _registered_producers(ext_dir) == [f"{name}/*"], (
            f"the oracle must count it conservatively: "
            f"{_registered_producers(ext_dir)}")

        # An EMPTY target cannot register anything, on either plane.
        link.unlink()
        empty = home / "checkout" / f"e-{name}"
        empty.mkdir(parents=True)
        link.symlink_to(empty, target_is_directory=True)
        assert capture_install._pi_entry_is_loadable(link) is False
        assert _registered_producers(ext_dir) == [], (
            _registered_producers(ext_dir))


def test_install_refuses_when_main_does_not_resolve_but_an_index_exists(home):
    """ROUND-21 P0, a REGRESSION the round-20 `main` branch introduced.

    `{index.js, package.json {"main":"hook.js"}}` with no `hook.js`: node's
    LOAD_AS_DIRECTORY falls through to `index.js`, so real Pi REGISTERS the
    producer. The round-20 branch returned `False` as soon as `main` was
    unresolvable and never consulted the index, so `install_capture` reported
    `ok=True` over `['reflect-hook.js', 'tortoise-capture.ts']` — two live
    producers, GREEN.

    Mutation: restore `return False` when `main` does not resolve — REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "index.js").write_text("export default function () {}\n")
    (target / "package.json").write_text('{"main": "hook.js"}')
    link = ext_dir / "reflect-hook.js"
    link.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert not res.ok, (
        f"GREEN over two live producers: {res.actions} / "
        f"{_registered_producers(ext_dir)}")
    assert "reflect-hook.js" in (res.error or ""), res.error


def test_install_refuses_an_extensionless_main_that_node_resolves(home):
    """ROUND-21 P0 — node appends `.js` to an extensionless `main`.

    `{"main": "hook"}` with `hook.js` present: real Pi registers the producer.
    Both planes answered `False`/`[]`, so `install_capture` reported `ok=True`
    over two live producers AND no row could see it.

    Mutation: tighten the predicate so a target must match exactly — REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    (target / "package.json").write_text('{"main": "hook"}')
    (ext_dir / "reflect-hook.js").symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert not res.ok, (
        f"GREEN over two live producers: {res.actions} / "
        f"{_registered_producers(ext_dir)}")


def test_install_refuses_when_the_index_entry_is_a_directory(home):
    """ROUND-22 P1 — PI TESTS `fs.existsSync`, NOT `is_file`.

    A DIRECTORY named `index.ts` (containing its own `index.js`) is a producer
    Pi REGISTERS, and `is_file()` counted it as nothing: `ok=True` over two live
    producers, measured on the first run, on a re-run, and on the legacy rename
    path too. One word, and the forbidden direction.

    ⛔ AND THIS ROW DOES NOT SEE THAT MUTANT (#14695 review, MEASURED): its
    fixture is suffix-named SYMLINKS, which the predicate answers with the
    CONSERVATIVE rule above the index loop, so mutating the predicate's index
    test to `.is_file()` left this row GREEN. The rows that RED on it are
    `test_a_legacy_index_entry_that_is_a_directory_IS_retired` and
    `test_dry_run_and_real_run_agree_when_the_index_entry_is_a_directory`, both
    of which build a real, non-suffixed directory — the only shape that reaches
    the loop. This row's own property is the conservative answer per name plus
    the install refusing, and it keeps pinning those.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    for name in (capture_install.PI_SECOND_PRODUCER_NAME, "reflect-hook.js"):
        target = home / "checkout" / f"t-{name}"
        (target / "index.ts").mkdir(parents=True)
        (target / "index.ts" / "index.js").write_text(
            "export default function () {}\n")
        (ext_dir / name).symlink_to(target, target_is_directory=True)

        assert capture_install._pi_entry_is_loadable(ext_dir / name) is True, (
            f"a directory named index.ts exists, and Pi registers it ({name})")

    res = install_capture("pi", home=home)
    assert not res.ok, (
        f"GREEN over two live producers: {res.actions}")


def test_oracle_counts_an_index_entry_that_is_a_directory(home):
    """The oracle counts a suffix-named symlink to a directory carrying a
    nested `index.ts` DIRECTORY, by the CONSERVATIVE rule — the same arm the
    predicate takes on that shape.

    ⛔ IT USED TO CLAIM THE ORACLE'S `.exists()` INDEX TEST AND COULD NOT SEE IT
    (#14695 review). A suffix-named symlink is answered by the conservative arm
    (`entry.is_symlink() and suffix_ok` -> non-empty target => `name/*`) BEFORE
    the index loop, so `.exists()` -> `.is_file()` in the oracle left this row
    GREEN — measured, not reasoned. Its assertion could not fail either: `assert
    got == [...] or got` is truthy for ANY non-empty list, so the comparison was
    dead weight while its prose read as a strict equality. Both are fixed: the
    value is PINNED, and the mutation named below is the arm this shape
    actually reaches.

    Mutation: drop the conservative arm from `_registered_producers` — the
    oracle falls through to the index loop and answers
    `reflect-hook.ts/index.ts` instead of `reflect-hook.ts/*`, so the pin REDs.

    The oracle's `exists`-not-`is_file` index test IS real and IS guarded — by
    `test_oracle_counts_a_legacy_index_entry_that_is_a_directory`, whose fixture
    is a real non-suffixed directory (the only shape that reaches the loop).
    MEASURED: with the oracle's index test mutated to `.is_file()`, that row
    REDs and this one stays green, which is why the attribution moved there.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "t"
    (target / "index.ts").mkdir(parents=True)
    (target / "index.ts" / "index.js").write_text("// nested\n")
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        target, target_is_directory=True)

    got = _registered_producers(ext_dir)
    assert got == [f"{capture_install.PI_SECOND_PRODUCER_NAME}/*"], (
        "a suffix-named symlink to a non-empty directory is counted by the "
        "conservative rule; an `index.ts` answer means the oracle fell through "
        f"to the index loop — got {got}")


def test_dry_run_does_not_claim_a_mechanism_on_an_unreadable_target(home):
    """ROUND-22 P1 (a regression) — the preview asserted the mechanism AND the
    count on the fail-closed branch, contradicting its own real run.

    Measured: real -> "could not be VERIFIED … MAY still register";
    dry (before the fix) -> "Pi still resolves it through resolveExtensionEntries
    … so both producers would stay registered"; real Pi on that shape registers
    NOTHING.

    Mutation: drop the `_post_unreadable` branch — REDs, and so does
    `test_dry_run_agrees_with_the_real_run_on_a_main_only_ts_link` if the
    removal inverts a verdict.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    manifest = target / "package.json"
    manifest.write_text('{"main": "hook.js"}')
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    try:
        dry = install_capture("pi", home=home, dry_run=True)
        real = install_capture("pi", home=home)
    finally:
        os.chmod(manifest, 0o644)

    dry_err = dry.error or ""
    assert not dry.ok, dry.actions
    assert "COULD NOT be verified" in dry_err, dry_err
    assert "resolveExtensionEntries" not in dry_err, dry_err
    assert "both producers would stay registered" not in dry_err, dry_err
    # The real run says the same thing, and neither claims a mechanism.
    real_err = real.error or ""
    assert not real.ok
    assert "could not be VERIFIED" in real_err or \
        "COULD NOT be verified" in real_err, real_err


def test_a_legacy_index_entry_that_is_a_directory_IS_retired(home):
    """ROUND-23 P2, on the plane where the transcription is load-bearing.

    `resolveExtensionEntries` tests `fs.existsSync(indexTs)`, so a DIRECTORY
    named `index.ts` (containing its own `index.js`) IS the legacy entry point
    and Pi registers it. The predicate learned that in round 22, but
    `_retire_pi_entry` still gated on `is_file() or is_symlink()` and renamed
    NOTHING — while the receipt claimed "retired the legacy extension's entry
    point inside … (files preserved)". Measured: `--dry-run` returned `ok=True`
    on the same tree the real run refused, i.e. the two moods disagreed in the
    false-PASS direction.

    With the fourth transcription fixed the retirement SUCCEEDS, so the correct
    assertion is the safety property, not a refusal.

    Mutation: `.exists()` -> `.is_file()` in `_retire_pi_entry`'s index gate —
    the rename stops happening and this row REDs on `ok`.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    (legacy / "index.ts").mkdir(parents=True)
    (legacy / "index.ts" / "index.js").write_text(
        "export default function () {}\n")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    # The entry point was ACTUALLY retired — the receipt says so, and the disk
    # agrees: no plain `index.ts`, the preserved name is in place.
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    assert not (disabled / "index.ts").exists(), (
        "the receipt claimed a retirement that did not happen")
    assert (disabled / "index.ts.disabled").exists()
    # The safety property, through the oracle.
    assert _registered_producers(ext_dir) == [capture_install.PI_EXTENSION_NAME], (
        f"one producer must register after the retirement; got "
        f"{_registered_producers(ext_dir)}")


def test_dry_run_and_real_run_agree_when_the_index_entry_is_a_directory(home):
    """The two moods must not disagree (#14342 round 23, findings 2 and 3).

    Before the fix: dry `ok=True` / real `ok=False` on this tree — a dry-run
    false PASS on the plane whose whole job is previewing the real run. The
    same class the reviewer's S5/N1 mutants showed was unpinned.

    Mutation: `.exists()` -> `.is_file()` in the dry-run post-rename model, or
    drop its `index.js` clause — this row REDs on the disagreement.
    """
    # BOTH index names, each as a DIRECTORY: the post-rename model has an
    # `index.ts` clause and an `index.js` clause and a mutant can survive in
    # either one, so both planes are exercised.
    for index_name in ("index.ts", "index.js"):
        sub_home = home / index_name.replace(".", "-")
        ext_dir = sub_home / ".pi" / "agent" / "extensions"
        ext_dir.mkdir(parents=True)
        target = home / f"checkout-{index_name}" / "hook"
        (target / index_name).mkdir(parents=True)
        (target / index_name / "nested.js").write_text("// nested\n")
        (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
            target, target_is_directory=True)
        assert capture_install._pi_entry_is_loadable(
            ext_dir / capture_install.PI_SECOND_PRODUCER_NAME) is True, (
            "premise: the link IS loadable before the run")

        dry = install_capture("pi", home=sub_home, dry_run=True)
        real = install_capture("pi", home=sub_home)

        assert dry.ok == real.ok, (
            f"the moods disagree on a `{index_name}`-as-directory target: dry "
            f"ok={dry.ok} ({dry.error!r}) vs real ok={real.ok} "
            f"({real.error!r})")


def test_the_landed_action_and_its_error_never_contradict(home):
    """ROUND-23 finding 1 — one `InstallResult`, one epistemic state.

    A suffix-named SYMLINK to a directory is renamed to
    `reflect-hook.ts.disabled`, which is a NON-SUFFIXED SYMLINK TO A DIRECTORY
    (not a plain file), so with an unreadable `package.json` the post-state
    assertion is a guess. The action line hard-coded "it is STILL an extension
    Pi loads" beside an error saying "could not be VERIFIED" — and real Pi
    registers nothing there.

    Mutation: hard-code the action clause to `_STILL_LOADED` — this row REDs.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// resolvable entry point\n")
    manifest = target / "package.json"
    manifest.write_text('{"pi": {"extensions": ["index.ts"]}}')
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    try:
        res = install_capture("pi", home=home)
    finally:
        os.chmod(manifest, 0o644)

    action = " ".join(res.actions)
    error = res.error or ""
    assert action, "a landed rename reported no action"
    if "could not be VERIFIED" in error:
        assert "STILL an extension Pi loads" not in action, (
            f"the action asserts the registration its own error declines to "
            f"assert: action={action!r} error={error!r}")


def test_oracle_counts_a_legacy_index_entry_that_is_a_directory(home):
    """Same rule, in the oracle — which transcribed the same `.is_file()` and
    is why no row could see the class (#14342 round 22, findings 1 and 5).

    Mutation: `.exists()` -> `.is_file()` in the oracle's index test — REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    (legacy / "index.ts").mkdir(parents=True)
    (legacy / "index.ts" / "index.js").write_text("// nested\n")

    got = _registered_producers(ext_dir)
    assert got, (
        "a real directory whose index.ts is a DIRECTORY is a producer Pi "
        "registers (fs.existsSync); the oracle must not count nothing")


def test_a_conservative_answer_is_reported_as_a_guess_not_a_measurement(home):
    """The conservative rule answers True for ANY non-empty target, which is a
    refusal-safe assumption and NOT a measurement — Pi ignores some of them
    (#14342 round 22, finding 4).

    Measured: `reflect-hook.js` → a directory containing only `notes.txt`; real
    Pi registers nothing, while the receipt said "is registered at
    reflect-hook.js". Safe verdict, false claim.

    Mutation: drop the conservative branch from `_pi_loadability_is_guessed` —
    REDs on the "could not be VERIFIED" wording.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "t"
    target.mkdir(parents=True)
    (target / "notes.txt").write_text("nothing Pi loads here\n")
    (ext_dir / "reflect-hook.js").symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)
    error = res.error or ""
    assert not res.ok, res.actions
    assert "could not be VERIFIED" in error, (
        f"the conservative answer was reported as a measurement: {error!r}")
    assert "is registered" not in error, error
    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    assert "could not be VERIFIED" in obstacle, obstacle


def test_pi_install_refuses_a_js_second_producer_rather_than_report_green(home):
    """NAME-EXACT IS NOT LOADABLE (#14342 round 19, finding 6).

    Pi's ``isExtensionFile`` accepts ``*.ts`` **or** ``*.js``, so
    ``reflect-hook.js`` is the same second capture producer under a name the
    guard never looked at. MEASURED before the fix: with it present,
    ``install_capture("pi")`` returned ``ok=True`` with ``actions`` naming only
    the seam and the ``.js`` copy untouched — a GREEN install with TWO producers
    registered, which is precisely the failure this guard exists to report.

    Mutation: drop the ``PI_SECOND_PRODUCER_OTHER_NAMES`` sweep — this row REDs
    on ``ok``.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    other = ext_dir / "reflect-hook.js"
    other.write_text("// a .js copy of the second producer\n")

    res = install_capture("pi", home=home)

    assert not res.ok, (
        f"a loadable `reflect-hook.js` beside the seam was reported GREEN: "
        f"{res.actions}")
    error = res.error or ""
    assert "second copy of the second capture producer" in error, error
    assert "reflect-hook.js" in error, error
    assert "captured twice" in error, error
    assert other.read_text() == "// a .js copy of the second producer\n"
    assert set(_registered_producers(ext_dir)) == {
        capture_install.PI_EXTENSION_NAME, "reflect-hook.js"}, (
        f"the tree really does carry two loadable producers: "
        f"{_registered_producers(ext_dir)}")


def test_assert_not_loadable_says_unverified_for_an_unreadable_entry(home):
    """The guard's own PROOF must not report its fail-closed guess as a
    measurement (#14342 round 19, finding 3).

    Mutation: drop the ``_pi_loadability_is_guessed`` branch — this row REDs.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "main.ts").write_text("// declared by the manifest\n")
    manifest = target / "package.json"
    manifest.write_text('{"pi": {"extensions": ["main.ts"]}}')
    link = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    link.symlink_to(target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    try:
        msg = capture_install._assert_pi_entry_not_loadable(link)
    finally:
        os.chmod(manifest, 0o644)

    assert msg, "an unreadable-but-guessed-loadable entry passed the assertion"
    assert "could not be VERIFIED" in msg, msg
    assert "STILL an extension Pi loads" not in msg, msg


def test_dry_run_agrees_with_the_real_run_on_a_main_only_ts_link(home):
    """The preview must not refuse a shape the real run completes GREEN (#14342
    round 21, finding 3 — the arm asked `_pi_loadability_is_guessed(retired)`
    about a path that does not exist under `--dry-run`, always got False, and
    refused anyway, while the real run renamed the link to a NON-suffixed name
    and finished `ok=True`).

    Mutation: make the dry-run symlink arm refuse unconditionally — this row
    REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    (target / "package.json").write_text('{"main": "hook.js"}')
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        target, target_is_directory=True)

    dry = install_capture("pi", home=home, dry_run=True)
    real = install_capture("pi", home=home)

    assert dry.ok, (
        f"the preview refused a shape the real run completes: {dry.error!r}")
    assert real.ok, real.error
    assert dry.changed_artifacts == (), dry.changed_artifacts
    assert "WOULD" in " ".join(dry.actions) or dry.actions, dry.actions


def test_legacy_obstacle_says_unverified_when_the_producer_cannot_be_read(home):
    """The hint must not assert a registration the predicate only GUESSED
    (#14342 round 21, finding 4): the installer says "could not be VERIFIED — it
    may still register" on that branch, so the mirror saying "is registered"
    made two surfaces of one guard contradict each other.

    Mutation: drop the `_pi_loadability_is_guessed` split from the mirror — REDs.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "hook"
    target.mkdir(parents=True)
    (target / "hook.js").write_text("export default function () {}\n")
    manifest = target / "package.json"
    manifest.write_text('{"pi": {"extensions": ["hook.js"]}}')
    (ext_dir / "reflect-hook.js").symlink_to(target, target_is_directory=True)
    os.chmod(manifest, 0o000)
    try:
        obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
        res = install_capture("pi", home=home)
    finally:
        os.chmod(manifest, 0o644)

    assert obstacle, "a refusing box reported no obstacle"
    assert "could not be VERIFIED" in obstacle, obstacle
    assert "is registered" not in obstacle, (
        f"the hint asserted a registration the predicate guessed: {obstacle!r}")
    assert not res.ok and "could not be VERIFIED" in (res.error or ""), res.error


def test_legacy_obstacle_mirrors_the_js_producer_refusal(home):
    """The hint predicate must not name a command that refuses (#14342 round
    20, finding 5). ``legacy_extension_obstacle`` is documented as "a
    human-readable sentence when install_capture would REFUSE"; the new `.js`
    refusal had no mirror, so `hooks status` stayed silent over a refusing box.

    Mutation: drop the `PI_SECOND_PRODUCER_OTHER_NAMES` loop from the predicate
    — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    (ext_dir / "reflect-hook.js").write_text("// a .js copy\n")

    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    assert obstacle, "a refusing box reported no obstacle"
    assert "reflect-hook.js" in obstacle, obstacle
    assert not install_capture("pi", home=home).ok, (
        "the predicate and the installer disagree")


def test_legacy_obstacle_names_a_still_loadable_retired_name_with_no_live_producer(
        home):
    """The retired name is GUARD STATE, not a by-product of this run (#14342
    round 24, finding 2).

    The installer re-reads ``retired`` on EVERY run and refuses whenever Pi
    still loads it. The mirror's arm was gated on ``lexists(active)``, so a box
    that carries ONLY the retired name — the exact shape this repo's REMOVED
    dashboard snippet produced, since it renamed a ``reflect-hook.ts``
    DIRECTORY to a name Pi still resolves — got a refusing installer and a
    SILENT hint. ``hooks status`` said nothing about a command that refuses.

    MEASURED before the fix: ``install_capture`` → ``ok=False`` ("every session
    is captured twice"), ``legacy_extension_obstacle`` → ``''``.

    Mutation: re-gate the mirror's retired arm on ``lexists(active)`` — this row
    REDs on the disagreement.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.mkdir()
    # A suffixed DIRECTORY is still resolved through `resolveExtensionEntries`,
    # so Pi loads it under any name — the retired name does not retire it.
    (retired / "index.ts").write_text("export default function () {}\\n")
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).exists(), (
        "this row is about the shape with NO live producer")

    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    res = install_capture("pi", home=home)

    assert not res.ok, (
        "the installer no longer refuses this shape, so this row pins nothing")
    assert obstacle, (
        "a refusing box reported no obstacle — the hint is silent over a verb "
        f"that refuses ({res.error!r})")
    assert capture_install.PI_SECOND_PRODUCER_DISABLED_NAME in obstacle, obstacle


def test_legacy_obstacle_stays_silent_on_a_converged_retired_name(home):
    """The new retired-name arm must not OVER-fire (#14342 round 24, finding 2).

    A converged box carries ``reflect-hook.ts.disabled`` as a plain FILE — the
    name ``isExtensionFile`` rejects (it ends ``.disabled``, not ``.ts``/``.js``)
    — so it is guard state, not a producer, and naming it would withhold a
    command that works.

    Mutation: drop the ``_pi_entry_is_loadable`` test from the mirror arm (refuse
    on any ``retired`` that exists) — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.write_text("// the retired producer, preserved\n")

    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    assert obstacle == "", (
        f"a converged box reported an obstacle: {obstacle!r}")
    assert install_capture("pi", home=home).ok, (
        "the predicate is silent but the installer refuses — they disagree")


def test_retire_pi_entry_refuses_to_overwrite_a_preserved_copy(home):
    """The plain-FILE branch must refuse like its siblings (#14342 round 25,
    finding 1).

    Every sibling branch refuses when the produced name already exists. This
    one called ``path.rename`` straight through, and ``Path.rename`` OVERWRITES
    on POSIX — so it was the single branch able to destroy a preserved copy
    while reporting success. MEASURED on the drift it enables: the preserved
    file's bytes became the live copy's and the install returned ``ok=True``.

    Mutation: drop the ``lexists(produced)`` guard — this row REDs on the bytes.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    live = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    live.write_text("// NEW VERSION FROM THE FARM\n")
    preserved = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    preserved.write_text("// PRESERVED OLD BYTES\n")

    # The preview must refuse too: the refusal is evaluated by the same code
    # that performs the rename, so a dry run cannot plan what the real one
    # refuses.
    planned = capture_install._retire_pi_entry(live, dry_run=True)
    assert planned and "overwrite preserved bytes" in planned, planned

    error = capture_install._retire_pi_entry(live)
    assert error and "overwrite preserved bytes" in error, error
    assert preserved.read_text() == "// PRESERVED OLD BYTES\n", (
        "the only preserved copy was overwritten")
    assert live.exists(), "the live producer was moved despite the refusal"


def test_retire_pi_entry_does_not_half_retire_a_two_entry_directory(home):
    """A refusal must describe an UNTOUCHED disk (#14695 review round 1, P2).

    The directory branch retires ``index.ts`` and ``index.js``, and it used to
    interleave check-and-rename per name. With BOTH present and an existing
    ``index.js.disabled`` it renamed ``index.ts`` first and then refused on
    ``index.js`` — so a retirement LANDED while the caller returned
    ``(False, [], msg)`` with no action naming it (the #10241 doctrine, which
    this module enforces on every other path). The same function serves both the
    second producer's plane and the legacy plane, so both were affected.

    Why this survived: the sibling collision test
    (``test_pi_install_refuses_to_overwrite_a_preserved_entry_point``) puts only
    ONE entry point in the directory, so it never exercises the ordering.

    Mutation: restore the per-name interleaved check-and-rename — this row REDs
    because ``index.ts`` is gone from the live directory despite the refusal."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// ts entry\n")
    (producer / "index.js").write_text("// js entry\n")
    # The obstacle is on the SECOND name only, so a per-name loop renames the
    # first one before it ever looks at it.
    (producer / "index.js.disabled").write_text("// DO NOT LOSE ME\n")

    # The preview must refuse too: the refusal is evaluated by the same code
    # that performs the renames.
    planned = capture_install._retire_pi_entry(producer, dry_run=True)
    assert planned and "overwrite preserved bytes" in planned, planned

    error = capture_install._retire_pi_entry(producer)
    assert error and "overwrite preserved bytes" in error, error

    # ⛔ The whole point: the refusal left NOTHING retired. A caller that gets
    # an error may not have a change on disk to discover by inspection.
    assert (producer / "index.ts").exists(), (
        "the retirement half-ran: index.ts was renamed away by a refusing call")
    assert not (producer / "index.ts.disabled").exists(), (
        "a refusing call left a retired entry point behind, named by no action")
    assert (producer / "index.js.disabled").read_text() == "// DO NOT LOSE ME\n", (
        "the only preserved copy was overwritten")


def test_retire_pi_entry_names_what_landed_when_a_later_rename_raises(
        home, monkeypatch):
    """An OSError on the SECOND rename must name what already landed (#14695
    review round 2, finding 2).

    The reorder above makes every REFUSAL describe an untouched disk, but the
    renames still raise inside ``_retire_pi_entry``'s function-wide
    ``except OSError`` arm — and that arm's own comment names "an immutable
    target", a PER-FILE condition that can hit the second entry and not the
    first. MEASURED before the fix: with ``Path.rename`` failing on
    ``index.js``, ``index.ts`` was already ``index.ts.disabled`` while the
    caller reported ``actions=()``.

    Mutation: return the bare ``except OSError`` message (drop the landed
    naming) — the ``PARTLY`` assertion below REDs over a modified disk.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// ts entry\n")
    (producer / "index.js").write_text("// js entry\n")

    real_rename = Path.rename

    def rename_fails_on_js(self, target, *args, **kwargs):
        if self.name == "index.js":
            raise PermissionError(1, "Operation not permitted", str(self))
        return real_rename(self, target, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename_fails_on_js)

    landed: list[Path] = []
    error = capture_install._retire_pi_entry(producer, renamed=landed)

    assert error and "PARTLY" in error, error
    assert "index.ts" in error, error
    assert [p.name for p in landed] == ["index.ts"], landed
    # The rename landed BEFORE the failure, and the bytes are preserved.
    assert (producer / "index.ts.disabled").read_text() == "// ts entry\n"
    assert not (producer / "index.ts").exists()


def test_retire_pi_entry_does_not_call_an_untouched_directory_partly_retired(
        home, monkeypatch):
    """The FIRST rename can raise too, and then NOTHING was retired (#14695
    review round 3).

    The half-landed arm above was written for an OSError on the SECOND rename,
    but the same ``except`` serves the first one — and a single-entry producer
    (``index.ts`` only, no ``index.js``) has no second rename at all, so it
    reaches an arm whose message still read "this directory is PARTLY retired;
    move the rest aside by hand". MEASURED before the fix: ``landed == []``,
    ``index.ts`` still present, and the install relayed "PARTLY retired" to the
    user. A receipt may not describe a disk state it did not measure — the
    rule the unreadable-manifest arms of this same function are written to keep.

    Mutation: drop the ``if not landed_here`` arm (fall back to the shared
    half-landed message) — the ``PARTLY``/``UNTOUCHED`` assertions below RED
    over an unmodified disk.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// ts entry\n")

    real_rename = Path.rename

    def rename_fails_on_ts(self, target, *args, **kwargs):
        if self.name == "index.ts":
            raise PermissionError(1, "Operation not permitted", str(self))
        return real_rename(self, target, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename_fails_on_ts)

    landed: list[Path] = []
    error = capture_install._retire_pi_entry(producer, renamed=landed)

    assert error and "PARTLY" not in error, error
    assert "UNTOUCHED" in error, error
    assert landed == [], landed
    # Nothing moved: the entry is still the live one and no retired name exists.
    assert (producer / "index.ts").read_text() == "// ts entry\n"
    assert not (producer / "index.ts.disabled").exists()


def test_install_does_not_report_a_partly_retired_producer_when_nothing_moved(
        home, monkeypatch):
    """The wrapper plane must not relay a state the disk is not in (#14695
    review round 3).

    ``_disable_pi_second_producer`` splices ``_retire_pi_entry``'s message into
    the receipt the USER reads, so a wrong claim one function down reaches the
    terminal verbatim. MEASURED before the fix: on a one-entry directory whose
    rename raises, ``install_capture`` printed "this directory is PARTLY
    retired; move the rest aside by hand" while ``index.ts`` was still in place
    and no action named any retirement.

    Mutation: drop the ``if not landed_here`` arm in ``_retire_pi_entry`` — the
    ``PARTLY`` assertion REDs, because the wrapper relays the claim.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// ts entry\n")

    real_rename = Path.rename

    def rename_fails_on_ts(self, target, *args, **kwargs):
        if self.name == "index.ts":
            raise PermissionError(1, "Operation not permitted", str(self))
        return real_rename(self, target, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename_fails_on_ts)

    res = install_capture("pi", home=home)

    assert not res.ok, "the install certified a box with two live producers"
    assert "PARTLY" not in (res.error or ""), res.error
    assert "nothing was retired" in (res.error or ""), res.error
    # No action may name a retirement: none happened.
    assert not [a for a in res.actions if "retired" in a], res.actions
    assert (producer / "index.ts").exists(), (
        "the entry point moved despite the refusal")


def test_legacy_plane_names_a_half_landed_retirement_in_its_receipt(
        home, monkeypatch):
    """The LEGACY plane's half of the same receipt rule (#14695 review round 3).

    ``_install_pi``'s legacy arm gained an action for a rename that landed
    before an OSError — and it had NO test at all: deleting the ``else`` branch
    that appends it left 315 rows green, so the receipt this branch exists to
    produce could regress silently. The second producer's plane gets its own row
    (``test_retire_pi_entry_names_what_landed_when_a_later_rename_raises``);
    this is the same fact on the plane the legacy extension is retired from,
    and the failure it prevents is a user told only FAILED over a disk where an
    entry point has already moved.

    Mutation: drop the ``else: for moved in legacy_renamed`` arm in
    ``_install_pi`` — the ``could not be fully retired`` assertion REDs while
    ``index.ts.disabled`` is on disk and named by no action.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy_disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    legacy_disabled.mkdir(parents=True)
    (legacy_disabled / "index.ts").write_text("// legacy ts entry\n")
    (legacy_disabled / "index.js").write_text("// legacy js entry\n")

    real_rename = Path.rename

    def rename_fails_on_js(self, target, *args, **kwargs):
        if self.name == "index.js":
            raise PermissionError(1, "Operation not permitted", str(self))
        return real_rename(self, target, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename_fails_on_js)

    res = install_capture("pi", home=home)

    assert not res.ok, "the install certified a half-retired legacy extension"
    # ⛔ The receipt must name what moved: the disk is modified, so a bare
    # FAILED leaves the user to discover it by inspection.
    named = [a for a in res.actions if "could not be fully retired" in a]
    assert named, (
        "a rename landed on disk and no action named it: "
        f"actions={res.actions} error={res.error!r}")
    assert "index.ts" in named[0], named[0]
    assert str(legacy_disabled) in named[0], named[0]
    assert (legacy_disabled / "index.ts.disabled").read_text() == (
        "// legacy ts entry\n"), "the retired bytes were not preserved"
    assert not (legacy_disabled / "index.ts").exists()


def test_legacy_obstacle_names_a_symlinked_directory_second_producer(home):
    """The hint must not stay silent on a shape the installer REFUSES and
    MUTATES (#14695 review round 2, finding 1).

    ``reflect-hook.ts`` as a SYMLINK to a directory holding ``index.ts``, with
    no retired copy yet: the installer renames the link and then refuses,
    because a non-suffixed ``.disabled`` link still resolves through
    ``resolveExtensionEntries`` and Pi registers the target's entry point — so
    ``tortoise install pi`` fails on EVERY attempt. The predicate answered
    ``''``, which is precisely the silent-over-a-refusing-verb drift it exists
    to stop.

    Mutation: delete the symlink-to-a-directory arm from
    ``legacy_extension_obstacle`` — the obstacle assertion REDs while the
    installer keeps refusing.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// producer\n")
    link = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    link.symlink_to(target, target_is_directory=True)

    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    assert obstacle, "the hint is silent over a verb that refuses on every run"
    assert "SYMLINK" in obstacle, obstacle

    res = install_capture("pi", home=home)
    assert not res.ok, "the installer certified a box this shape keeps refusing"
    # The mutating refusal is the fact that made the silence wrong.
    assert not link.is_symlink(), "the link was not renamed"
    assert (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists()


def test_legacy_obstacle_stays_silent_on_a_symlinked_INERT_directory(home):
    """The new arm must not over-report (#14695 review round 2, finding 1).

    A link to a directory with NO entry point and no manifest is retired
    silently by the installer (nothing Pi resolves through it), so the hint must
    stay silent — otherwise the fix for the silent shape becomes a hint that
    withholds a command which works, the opposite drift.

    Mutation: answer on ``is_symlink() and is_dir()`` alone, dropping the
    entry-point test — this row REDs on a successful install.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "notes.txt").write_text("nothing Pi resolves\n")
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        target, target_is_directory=True)

    assert capture_install.legacy_extension_obstacle("pi", ext_dir) == ""
    res = install_capture("pi", home=home)
    assert res.ok, res.error


def test_legacy_obstacle_names_a_symlinked_retired_copy(home):
    """The mirror must use the installer's PREDICATE, not a digest (#14342
    round 25, finding 2).

    ``_sha256_file`` follows a link, so a ``retired`` that IS a link to the live
    producer yields two equal digests read from ONE file — the hint answered
    ``''`` while the installer refused at its ``is_symlink() or not is_file()``
    guard. MEASURED before the fix: hint ``''``, ``ok=False`` ("…exists and is
    not a regular file").

    Mutation: put the digest comparison back ahead of the link/regular-file
    test — this row REDs on the missing obstacle.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    live = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    live.write_text("// the live producer\n")
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(live)

    obstacle = capture_install.legacy_extension_obstacle("pi", ext_dir)
    res = install_capture("pi", home=home)

    assert not res.ok, (
        "the installer no longer refuses this shape, so this row pins nothing")
    assert obstacle, (
        f"the hint was silent over a refusing verb ({res.error!r})")
    assert "not a regular file" in obstacle, obstacle



def test_registered_producers_helper_models_the_manifest_branch(home):
    """The TEST ORACLE must model the same rule the module does, including
    ``resolveExtensionEntries``' manifest branch (#14342 round 17, finding 3).

    It used to read only ``index.ts`` / ``index.js`` while its own docstring
    stated the full rule, so a directory declaring ``pi.extensions`` read as
    ``[]`` here and ``True`` in ``_pi_entry_is_loadable`` — two oracles that
    disagree, which is exactly how a future one-producer assertion over such a
    shape becomes a silent false PASS.

    Mutation: drop the manifest branch from the helper (back to index files
    only) — this row REDs on the disagreement.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "main.ts").write_text("// declared by the manifest\n")
    (producer / "package.json").write_text(
        '{"pi": {"extensions": ["main.ts"]}}')

    assert capture_install._pi_entry_is_loadable(producer) is True, (
        "the module's predicate must register a manifest-declared entry")
    assert _registered_producers(ext_dir) == [
        f"{capture_install.PI_SECOND_PRODUCER_NAME}/main.ts"], (
        "the test oracle must agree with the module's predicate — a manifest "
        "declaring an existing entry IS a registration")


def test_pi_install_refuses_a_farm_recreated_second_producer_that_differs(home):
    """A re-created copy that DIFFERS is not a farm sync of the same bytes — a
    human or another tool changed it, and deleting it would destroy that. Refuse.

    Mutation: compare nothing (remove the live copy regardless)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.write_text("// the copy we retired\n")
    recreated = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    recreated.write_text("// a DIFFERENT producer, edited by hand\n")

    res = install_capture("pi", home=home)

    assert not res.ok
    assert "DIFFERENT bytes" in res.error, res.error
    assert recreated.read_text() == "// a DIFFERENT producer, edited by hand\n"


def test_pi_install_refuses_a_second_producer_that_is_a_package_directory(home):
    """A directory at ``reflect-hook.ts`` declaring ``pi.extensions`` is
    loadable AND cannot be retired by renaming its files (the manifest would
    point at nothing), so the install must refuse rather than rename a
    directory into a name the loader treats as a subdirectory and still loads.

    Mutation: rename the directory (``reflect-hook.ts.disabled/`` is still
    resolved through its index file — a green install over a live producer)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    # The declared entry must EXIST: Pi's `resolveExtensionEntries` takes the
    # manifest branch only when it resolves, and otherwise falls back to
    # `index.ts` (which this installer WOULD retire) — so a manifest naming a
    # missing file is a retirable shape, not a refusal (#14342 cycle 3).
    (producer / "package.json").write_text('{"pi": {"extensions": ["a.ts"]}}\n')
    (producer / "a.ts").write_text("// producer\n")
    (producer / "index.ts").write_text("// producer\n")

    res = install_capture("pi", home=home)

    assert not res.ok
    assert "pi.extensions" in res.error, res.error
    assert producer.is_dir(), "a directory producer was renamed by the installer"
    assert (producer / "index.ts").exists(), (
        "the refusal half-retired the directory: its entry point was renamed "
        "even though the install reported failure")
    assert not (producer / "index.ts.disabled").exists()
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists(), (
        "a directory was renamed to a name Pi still loads as a subdirectory")
    assert set(_registered_producers(ext_dir)) == {
        capture_install.PI_EXTENSION_NAME,
        f"{capture_install.PI_SECOND_PRODUCER_NAME}/a.ts",
    }, (
        f"the producer must still be LOADED after the refusal — the box would "
        f"otherwise have stopped capturing: {_registered_producers(ext_dir)}")
    # ⛔ NOT `index.ts`: Pi's `resolveExtensionEntries` takes the MANIFEST branch
    # when it resolves and never falls back to the index, so `a.ts` is what
    # registers here. Asserting `index.ts` asserted a rule Pi does not implement
    # — and the oracle only agreed with it because it did not model the manifest
    # branch either (#14342 round 17, finding 3).


def test_pi_entry_is_loadable_mirrors_resolve_extension_entries(tmp_path):
    """`_pi_entry_is_loadable` is `resolveExtensionEntries`, not "is the array
    non-empty".

    Pi filters the declared entries down to the ones that RESOLVE and takes the
    manifest branch only when something survives; with nothing surviving it
    falls through to `index.ts`/`index.js`. `readPiManifest` drops the field
    entirely unless every element is a string.

    Mutation: `if isinstance(entries, list) and entries: return True` — the two
    NOT-loadable rows go True and the installer then calls a producer it has
    already retired "STILL an extension Pi loads", on every run."""
    def mk(name: str, manifest: str | None, files: tuple[str, ...]) -> Path:
        d = tmp_path / name
        d.mkdir()
        if manifest is not None:
            (d / "package.json").write_text(manifest)
        for f in files:
            (d / f).write_text("// producer\n")
        return d

    # A declaration whose entries do not RESOLVE contributes no entry point,
    # so the index fallback decides — and with no index there is none.
    assert capture_install._pi_entry_is_loadable(
        mk("missing-only", '{"pi": {"extensions": ["missing.ts"]}}', ())
    ) is False
    assert capture_install._pi_entry_is_loadable(
        mk("missing-then-index", '{"pi": {"extensions": ["missing.ts"]}}',
           ("index.ts",))
    ) is True
    # A declaration that resolves IS an entry point, index or no index.
    assert capture_install._pi_entry_is_loadable(
        mk("declared", '{"pi": {"extensions": ["a.ts"]}}', ("a.ts",))
    ) is True
    # A mixed array is not a manifest Pi reads, so it falls through to index.
    assert capture_install._pi_entry_is_loadable(
        mk("mixed-no-index", '{"pi": {"extensions": ["a.ts", 5]}}',
           ("a.ts",))
    ) is False
    assert capture_install._pi_entry_is_loadable(
        mk("mixed-index", '{"pi": {"extensions": ["a.ts", 5]}}',
           ("a.ts", "index.ts"))
    ) is True


def test_pi_install_retires_a_directory_producer_whose_manifest_names_a_missing_file(home):
    """A manifest naming only a missing file is a RETIRABLE shape: Pi falls
    back to `index.ts`, so retiring the entry point does stop the producer —
    and the install must converge instead of refusing forever.

    Mutation: model the manifest branch of `_pi_entry_is_loadable` as "the
    array is non-empty". The retirement lands, the post-retirement assertion
    then calls the very same directory loadable, and `tortoise install pi`
    fails on this shape on every run with a message that is false on both
    counts ("STILL an extension Pi loads — … both capture producers stay
    live")."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "package.json").write_text('{"pi": {"extensions": ["missing.ts"]}}\n')
    (producer / "index.ts").write_text("// producer\n")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert (producer / "index.ts.disabled").read_text() == "// producer\n"
    assert (producer / "package.json").exists(), "the user's manifest was edited"
    assert "reflect-hook.ts/index.ts" not in _registered_producers(ext_dir), (
        f"the producer is still registered: {_registered_producers(ext_dir)}")
    # CONVERGENCE, not a one-shot: the shape is stable, so run 2 is green too.
    assert install_capture("pi", home=home).ok


def test_pi_install_retires_a_directory_producer_whose_manifest_is_not_a_string_array(home):
    """`{"pi": {"extensions": ["a.ts", 5]}}` is not a manifest Pi reads at all
    (`readPiManifest` requires EVERY element to be a string), so the loader
    falls through to `index.ts`: the directory is retirable, and refusing it
    would leave a live producer while blaming a manifest the loader ignores.

    Mutation: filter the declared entries per element instead of requiring the
    array Pi requires — the refusal fires and the producer stays registered."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "package.json").write_text('{"pi": {"extensions": ["a.ts", 5]}}\n')
    (producer / "a.ts").write_text("// a resolved entry Pi IGNORES\n")
    (producer / "index.ts").write_text("// producer\n")

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert (producer / "index.ts.disabled").read_text() == "// producer\n"
    assert (producer / "a.ts").read_text() == "// a resolved entry Pi IGNORES\n", (
        "the installer edited a manifest entry the loader does not honour")
    assert "reflect-hook.ts/index.ts" not in _registered_producers(ext_dir), (
        f"the producer is still registered: {_registered_producers(ext_dir)}")


def test_pi_install_retires_a_directory_second_producer_in_place(home):
    """A directory at ``reflect-hook.ts`` with no ``pi.extensions`` (only
    ``index.ts``) cannot be retired by renaming the DIRECTORY — a suffixed
    directory is still resolved through its index file — so its entry point is
    retired INSIDE it and the directory keeps its own name.

    The fail-closed assertion that follows the retirement has to read the path
    the loader consults. ``_assert_pi_entry_not_loadable(retired)`` is INERT
    here: ``retired`` (``reflect-hook.ts.disabled``) is never created on this
    shape, so ``lexists`` is False and the guard can never fire (#14342 review
    round 2, finding 3). This pins the outcome AND the receipt: the action must
    name the entry point it retired, not a rename to a path this shape never
    creates.

    Mutation: word the action as a rename to ``retired`` — the receipt
    assertion below REDs over a path that does not exist."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    body = "// the other producer, shipped as a directory\n"
    (producer / "index.ts").write_text(body)

    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert (producer / "index.ts.disabled").read_text() == body, (
        "the entry point's bytes were not preserved")
    assert not (producer / "index.ts").exists()
    assert producer.is_dir(), (
        "the directory was renamed: a dot/suffixed directory is STILL loaded")
    assert not (ext_dir
                / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists(), (
        "a directory was renamed to a name Pi still loads as a subdirectory")
    producers = _registered_producers(ext_dir)
    assert producers == [capture_install.PI_EXTENSION_NAME], producers
    retirement = next(a for a in res.actions
                      if "second capture producer" in a)
    assert "index.ts" in retirement, retirement
    assert str(ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME) not in (
        retirement), (
        f"the receipt names a path this shape never creates: {retirement}")


def test_pi_install_refuses_when_the_retired_second_producer_still_loads(home):
    """A SYMLINK to a directory at ``reflect-hook.ts`` retires NOTHING by
    being renamed: ``discoverExtensionsInDir`` resolves symlinks through
    ``resolveExtensionEntries`` too, so ``reflect-hook.ts.disabled`` (a link to
    a directory holding ``index.ts``) is STILL a loaded extension. The install
    must fail closed and say the producer is still live.

    This is also the NON-VACUITY proof for the post-retirement assertion: it is
    the shape where ``retired`` exists AND is loadable, so a guard reading the
    wrong path (or none) would report success over two live producers.

    Mutation: assert only on ``active`` (absent after the rename, so the
    fail-closed guard cannot fire) — the install reports ok here."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    real = home / "checkout" / "reflect-hook"
    real.mkdir(parents=True)
    body = "// the other producer, checked out elsewhere\n"
    (real / "index.ts").write_text(body)
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).symlink_to(
        real, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert not res.ok, res.actions
    assert "STILL an extension Pi loads" in (res.error or ""), res.error
    # Non-destructive: the link was moved aside, never deleted, and the
    # checkout it points at is untouched.
    assert (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
            ).is_symlink()
    assert (real / "index.ts").read_text() == body
    # #10241's doctrine, applied to a failure AFTER the mutation: the rename
    # DID land, so the receipt names it. A failure reporting zero actions over
    # a modified disk is what that doctrine exists to prevent (#14342 review,
    # final round finding 3).
    assert any("retired" in action for action in res.actions), res.actions


def test_pi_install_refuses_a_still_loadable_retired_second_producer_every_run(home):
    """The retired name is GUARD STATE, not a by-product of the run that wrote
    it: a refusal that fires only once is not a guard.

    Run 1 renames a SYMLINK-to-directory producer and correctly refuses (the
    renamed link still loads). Run 2 — the natural response to a failed
    install — used to find ``reflect-hook.ts`` absent, answer "nothing to do",
    and report a GREEN install with two producers live: the same false PASS,
    one re-run later (#14342 review, final round finding 1).

    Mutation: check ``retired`` only right after a same-run rename — run 2
    returns ok.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    body = "// the other producer, checked out elsewhere\n"
    (target / "index.ts").write_text(body)
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(target, target_is_directory=True)

    for attempt in (1, 2):
        res = install_capture("pi", home=home)

        assert not res.ok, f"run {attempt} reported a green install: {res.actions}"
        assert "still" in (res.error or "").lower(), res.error
        # Non-destructive: nothing is touched, so the refusal repeats.
        assert retired.is_symlink()
        assert (target / "index.ts").read_text() == body


def test_pi_legacy_obstacle_names_the_second_producers_collision(home):
    """The obstacle predicate is a MIRROR of the installer's own refusals, and
    its whole job is to keep `hooks status`/`doctor` from naming a command that
    refuses. A second producer + a DIFFERENT retired copy is a refusal the
    installer makes, so the mirror must report it too.

    Mutation: extend the installer without extending the mirror (status
    recommends a verb that now exits 1, naming no obstacle)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    (ext_dir / capture_install.PI_SECOND_PRODUCER_NAME).write_text("// live\n")
    (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).write_text(
        "// different\n")

    hint = capture_install.legacy_extension_obstacle("pi", ext_dir)

    assert hint, "the mirror did not report a collision the installer refuses"
    assert "move one aside" in hint
    # ...and the installer really does refuse that exact shape, so the two
    # cannot drift apart silently.
    res = install_capture("pi", home=home)
    assert not res.ok and "DIFFERENT bytes" in res.error, res.error


def test_pi_install_never_unlinks_a_legacy_symlink_before_the_seam_is_verified(home):
    """The legacy SYMLINK branch is the one early step that really stops a
    producer loading (a dot-directory rename stops nothing), so unlinking it
    before the write left a box with ZERO producers when that write failed —
    measured on a fresh home with ENOSPC (#14342 review cycle 3).

    Mutation: restore `legacy.unlink()` inside the pre-write block."""
    checkout = home / "agent-infra" / "extensions" / "tortoise-capture"
    checkout.mkdir(parents=True)
    (checkout / "index.ts").write_text("// legacy producer\n")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    legacy = ext_dir / "tortoise-capture"
    legacy.symlink_to(checkout, target_is_directory=True)
    real_atomic = capture_install._atomic_bytes

    def _fails(target, data, mode):
        if target.name == capture_install.PI_EXTENSION_NAME:
            raise OSError(28, "No space left on device")
        return real_atomic(target, data, mode)

    capture_install._atomic_bytes = _fails
    try:
        res = install_capture("pi", home=home)
    finally:
        capture_install._atomic_bytes = real_atomic

    assert not res.ok
    assert legacy.is_symlink(), (
        "a failed install unlinked the only working producer symlink")
    assert "tortoise-capture/index.ts" in _registered_producers(ext_dir), (
        f"the box now captures nothing: {_registered_producers(ext_dir)}")


def test_pi_install_refuses_to_overwrite_a_preserved_entry_point(home):
    """`Path.rename` overwrites on POSIX, so retiring `index.ts` over an
    existing `index.ts.disabled` would destroy preserved bytes inside an
    install that reports success (#14342 review cycle 3).

    Mutation: drop the `lexists(preserved)` guard."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / "tortoise-capture"
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// the live producer\n")
    preserved_dir = ext_dir / capture_install.PI_DISABLED_DIRNAME
    preserved_dir.mkdir(parents=True)
    (preserved_dir / "index.ts.disabled").write_text("// DO NOT LOSE ME\n")
    # Move the live dir aside manually so only the retirement step is exercised.
    (ext_dir / "tortoise-capture").rename(ext_dir / "legacy-live")
    (preserved_dir / "index.ts").write_text("// the live producer\n")

    res = install_capture("pi", home=home)

    assert not res.ok, res.actions
    assert (preserved_dir / "index.ts.disabled").read_text() == "// DO NOT LOSE ME\n", (
        "a preserved entry point was overwritten by the retirement")
    assert (preserved_dir / "index.ts").exists(), (
        "the retirement half-ran over a preserved copy")


def test_pi_install_asserts_the_resolved_target_instead_of_trusting_the_write(
        home, monkeypatch):
    """#10241: an install may not report success over bytes it has NOT read
    back. The Pi seam is a hand-copied file, so the installed copy is a
    SNAPSHOT — and a snapshot can still be the previous generation after a
    write that silently did not land (an immutable/overlay destination, an
    external writer, or any future early return).

    The assertion is driven by a REAL stale copy on disk plus a write that
    does not land — the exact shape of the measured divergence (installed
    generation 14 vs shipped 15 on the reference box), and it must name BOTH
    paths and BOTH digests, because "some file differs" is not actionable.

    Mutation: drop the post-write `assert_seam_target` call in `_install_pi` —
    the installer returns `ok`/`changed`/`installed …` over the stale
    generation, which is the silent divergence the issue names."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    stale = (b"// tortoise-hook-version: 14\n"
             b"// the previous generation\nexport default {};\n")
    dst.write_bytes(stale)
    monkeypatch.setattr(capture_install, "_atomic_bytes",
                        lambda dst, data, mode: None)

    res = install_capture("pi", home=home)

    assert not res.ok, (
        f"the install claimed success over unverified bytes: {res.actions}")
    shipped = hook_install.ARTIFACT_CONTRACTS["pi"].source
    assert str(dst) in res.error, res.error
    assert str(shipped) in res.error, res.error
    assert hashlib.sha256(stale).hexdigest() in res.error, res.error
    assert hashlib.sha256(_PI).hexdigest() in res.error, res.error
    assert dst.read_bytes() == stale, "the fixture's stale copy was overwritten"
    # The writes that DID land are still reported on the failure result, so a
    # caller cannot hide completed state behind a failure (#10241 review).
    assert any("backed up" in a for a in res.actions), res.actions


def test_pi_install_fails_when_the_write_leaves_no_file_at_all(home, monkeypatch):
    """#10241 review: the ABSENT shape, which the read-side verdict deliberately
    does not own. After a real write, a missing loaded path is THIS install's
    failure — before this test's fix the installer returned
    `ok=True/changed=True/installed …` over a path that does not exist, which is
    the same "success claimed from write intent" class the issue exists to
    close.

    Mutation: drop `require_present=True` from `_install_pi`'s call (the assert
    then answers "" for absence and the install passes)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    # A writer that does not create the file — an external reaper racing the
    # install, or an overlay/immutable destination whose rename does not land.
    monkeypatch.setattr(capture_install, "_atomic_bytes",
                        lambda dst, data, mode: None)

    res = install_capture("pi", home=home)

    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    assert not dst.exists()
    assert not res.ok, f"the install claimed success over a missing file: {res.actions}"
    assert str(dst) in res.error, res.error


def test_pi_install_reports_the_seam_assertion_instead_of_claiming_success(
        home, monkeypatch):
    """The WIRING, which had no test: every assertion in
    `test_pi_install_passes_the_resolved_target_assertion` still holds with the
    `assert_seam_target` call DELETED from `_install_pi` (its direct calls
    re-derive the verdict), so a divergence could stop reaching the result
    without a single RED.  Injects a verdict and pins that `_install_pi`
    surfaces it as the install's FAILURE, with `require_present=True`.

    Mutation: drop the `if not dry_run: divergence = assert_seam_target(...)`
    block from `_install_pi` (the injected verdict never reaches the result —
    RED)."""
    verdict = ("the file pi LOADS is not the file this repo SHIPS: injected "
               "divergence")
    seen: list[tuple[str, bool]] = []

    def _fake(harness, *, home=None, require_present=False):
        seen.append((harness, require_present))
        return verdict

    monkeypatch.setattr(capture_install, "assert_seam_target", _fake)

    res = install_capture("pi", home=home)

    assert not res.ok, (
        "the install claimed success over the assertion's divergence: "
        f"{res.actions}")
    assert res.error == verdict, res.error
    # The installer just wrote the path, so it asks the ABSENT-aware question.
    assert seen == [("pi", True)], seen


def test_pi_install_passes_the_resolved_target_assertion(home):
    """The passing direction: an install that DID land is asserted clean, so
    the new check cannot be satisfied by refusing everything.

    Mutation: return a divergence unconditionally from `assert_seam_target`
    (every install fails) — or compare the shipped file against itself
    (every stale install passes); this pins that a real install is VERIFIED,
    not merely assumed.  It does NOT pin the WIRING (its own direct calls to
    the assertion re-derive the verdict, so deleting the call from `_install_pi`
    leaves this green) — `test_pi_install_reports_the_seam_assertion_instead_
    of_claiming_success` is that test."""
    res = install_capture("pi", home=home)

    assert res.ok, res.error
    assert res.changed
    dst = home / ".pi" / "agent" / "extensions" / capture_install.PI_EXTENSION_NAME
    assert dst.read_bytes() == _PI
    assert capture_install.assert_seam_target("pi", home=home) == ""
    # The no-op re-run asserts the same thing: "already current" is a claim
    # about the file on disk, not about this run's intent.
    again = install_capture("pi", home=home)
    assert again.ok, again.error
    assert capture_install.assert_seam_target("pi", home=home) == ""


def test_seam_target_assertion_names_both_paths_for_a_stale_install(home):
    """A stale install — no fault injection, just the state the reference box
    was measured in — fails the assertion with a message naming the installed
    path AND the shipped path, with both digests.

    Mutation: report the installed path only, or compare generations instead
    of bytes (a prose-only seam edit moves the bytes without moving the
    generation the reader trusts, so a marker-only check passes it)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    stale = (b"// tortoise-hook-version: 15\n"
             b"// hand-edited, same marker\nexport default {};\n")
    dst.write_bytes(stale)

    msg = capture_install.assert_seam_target("pi", home=home)

    shipped = hook_install.ARTIFACT_CONTRACTS["pi"].source
    assert msg, "a stale/hand-edited installed seam passed the assertion"
    assert str(dst) in msg, msg
    assert str(shipped) in msg, msg
    assert hashlib.sha256(stale).hexdigest() in msg, msg
    assert hashlib.sha256(_PI).hexdigest() in msg, msg
    assert "older or locally edited" in msg, msg


def test_seam_target_assertion_calls_a_newer_install_newer_not_stale(home):
    """#10241 review: bytes-always must not collapse `ahead-artifact` into
    "older logic". An install from a NEWER CLI is still not the file this repo
    ships (both paths, both digests) — but accusing it of older logic invites a
    DOWNGRADE of a healthy seam, which is a wrong outcome for the read-side
    callers this function is exported for.

    #10241 review (cycle 5): the fixture's generation is DERIVED from the
    shipped seam, never a literal. `16` is only "newer" while the shipped
    generation is 15, and the seam's own header mandates a bump on ANY
    behavioural edit — so on the bump to 16 `found == expected`, the NEWER
    branch stops firing, and both assertions below go RED for a reason that
    has nothing to do with the mutation this test guards (and it stays RED for
    every later generation). The sibling fifty lines down derives its
    generation the same way; the pre-existing ahead-artifact test uses an
    unreachable 9999.

    Mutation: always emit the "older or locally edited" sentence."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    # The generation the shipped seam declares, +1: "a much newer CLI" with no
    # constant to drift.
    expected = hook_install.read_hook_version(
        hook_install.ARTIFACT_CONTRACTS["pi"].source)
    newer_gen = (expected + 1) if expected else 9999
    newer = (f"// tortoise-hook-version: {newer_gen}\n"
             "// from a newer CLI\n").encode()
    (ext_dir / capture_install.PI_EXTENSION_NAME).write_bytes(newer)

    msg = capture_install.assert_seam_target("pi", home=home)

    assert msg, "a newer installed seam was reported as clean"
    assert "NEWER" in msg, msg
    assert "older or locally edited" not in msg, msg


def test_seam_target_assertion_never_reads_a_non_regular_file(home):
    """#10241 review: `open()` on a FIFO BLOCKS, so a checker without a
    regular-file guard hangs the caller instead of answering — while the
    sibling detector (`hook_install.detect_artifact_install`) deliberately
    reports a non-regular artifact WITHOUT reading it. This pins that parity
    (and `_sha256_file`'s `is_file` gate) with a real FIFO, under a timeout so
    a regression FAILS rather than hanging the suite.

    Mutation: drop the `resolved.is_file()` sentence (the FIFO then falls to
    `_sha256_file`, whose own gate answers None, so the message says
    "unreadable" instead of naming a non-regular file — RED), and the
    `_sha256_file` gate is pinned by the DIRECT call at the end, which hangs
    without it (the alarm turns that hang into a RED failure)."""
    from tests._signal_hygiene import harness_safe_sigalrm

    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    fifo = ext_dir / capture_install.PI_EXTENSION_NAME
    os.mkfifo(fifo)

    def _alarm(signum, frame):  # pragma: no cover - only fires on regression
        raise AssertionError("assert_seam_target HUNG on a FIFO")

    # #7655: the alarm goes through `harness_safe_sigalrm`, never a bare
    # `signal.alarm` — pytest-timeout owns `ITIMER_REAL` for this item, and a
    # bare disarm would leave a later hang in the test uncaught.
    with harness_safe_sigalrm(10, _alarm):
        msg = capture_install.assert_seam_target("pi", home=home)
        # The reader's own regular-file gate, reached DIRECTLY: it is the
        # TOCTOU backstop the resolve-time guard cannot cover, so it gets its
        # own assertion instead of riding on the sentence above.
        assert capture_install._sha256_file(fifo) is None

    assert msg, "a FIFO at the loaded path was reported as clean"
    assert str(fifo) in msg, msg
    assert "not a regular file" in msg, msg


def test_seam_target_assertion_reports_an_unstattable_resolved_target(
        home, monkeypatch):
    """#10241 review (cycle 5): the round-3 finding returned as UNVERIFIED —
    "does `Path.is_file()` re-raise EACCES on this repo's floor?"  It does:
    measured on 3.12.13, a leaf symlink whose target sits under a mode-000
    directory gives `exists() -> PermissionError`, `resolve() -> <a path>` (it
    swallowed the error) and `resolved.is_file() -> PermissionError`.  So the
    stat between the two errno-discriminating ones must carry its own
    `except`, or a `doctor` / startup caller gets a traceback out of a
    function whose docstring promises "a sentence instead of a traceback".

    FAULT-INJECTED, stated as such: the window is a TOCTOU race — the
    `os.stat(loaded)` a few lines earlier already followed this exact path — so
    the real state cannot be produced deterministically.  The injection raises
    from `Path.is_file` for the resolved seam only, which is precisely what
    3.12 does under an unsearchable parent.

    Mutation: move `resolved.is_file()` back OUTSIDE the `try` (the injected
    `PermissionError` escapes the function — RED with a traceback, not with a
    missing sentence)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.write_bytes(b"// tortoise-hook-version: 14\n// stale\n")
    guarded = dst.resolve()

    real_is_file = Path.is_file

    def _is_file(self, *args, **kwargs):
        if Path(self) == guarded:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", _is_file)

    msg = capture_install.assert_seam_target("pi", home=home)

    assert msg, "a seam whose target cannot be stat'ed was reported as clean"
    assert "cannot be inspected" in msg, msg
    assert "PermissionError" in msg, msg
    assert str(guarded) in msg, msg


def test_seam_target_assertion_names_the_resolved_target_of_a_symlink(home):
    """A `verified-target` install is graded on the bytes Pi LOADS, so the
    message must name the RESOLVED target as well as the loaded path — a user
    reading only the loaded path would edit the wrong file.

    Mutation: drop the `via` segment from the sentence (the path the bytes were
    actually read from disappears — the assertion below reds).  Hashing
    `loaded` instead of `resolved` does NOT red this test (``open`` follows the
    link, so the digest is identical); the load-bearing part is the reported
    resolution, which is what the assertion pins.

    The remedy here is the PLAIN one, and that is load-bearing too: this link
    resolves INSIDE the install home, a state `_install_pi` accepts (the atomic
    write replaces the link), so demanding an unlink would be the needless
    manual step `is_manual_fix` records as the cheaper error.  The out-of-home
    direction is pinned by the sibling test below."""
    real_home = home.resolve()
    ext_dir = real_home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    old_copy = real_home / "old-checkout" / capture_install.PI_EXTENSION_NAME
    old_copy.parent.mkdir(parents=True)
    old_copy.write_bytes(b"// tortoise-hook-version: 14\n// stale\n")
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(old_copy)

    msg = capture_install.assert_seam_target("pi", home=real_home)

    shipped = hook_install.ARTIFACT_CONTRACTS["pi"].source
    assert msg, "a symlinked install pointing at a stale copy passed"
    assert str(dst) in msg, msg
    assert f"which resolves to {old_copy}" in msg, msg
    assert str(shipped) in msg, msg
    # The plain remedy, because the installer really does accept this state...
    assert install_capture("pi", home=real_home, dry_run=True).ok, (
        "the plain-remedy premise is false: this link is one the installer "
        "refuses, so the message must name the unlink step")
    # ...and the message says so, rather than sending the user to an unlink
    # they do not need.
    assert "Re-run `tortoise install pi` to replace it." in msg, msg
    assert "unlink" not in msg, msg


def test_seam_target_assertion_names_the_unlink_step_for_an_out_of_home_symlink(
        home, tmp_path):
    """#10241 review: for a seam symlinked to a checkout OUTSIDE `$HOME` — the
    ordinary "I symlinked the installed extension to the copy in my repo"
    shape — the installer REFUSES (`_symlink_escape`, pinned as a refusal twice
    in this suite), so the older/edited divergence message's only remedy
    ("Re-run `tortoise install pi` to replace it") is a dead end and the step
    that unblocks it (unlink) is missing.  The message must name the user's
    step first, from the installer's OWN guard rather than a re-derived one.

    Mutation: emit the unconditional "Re-run `tortoise install pi` to replace
    it." remedy (the pre-fix sentence — RED on the `unlink` assertion), or
    condition the remedy on `via` instead of the installer's guard (a
    symlinked ANCESTOR sets `via` while the installer accepts, which REDs the
    in-home sibling above and does not satisfy this one's premise)."""
    real_home = home.resolve()
    ext_dir = real_home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    # A checkout outside `$HOME`; `tmp_path` is outside `tmp_path/home`, and a
    # resolved parent keeps `str(resolved)` equal to the path written here.
    outside_dir = tmp_path.resolve() / "my-repo"
    outside_dir.mkdir()
    outside = outside_dir / capture_install.PI_EXTENSION_NAME
    shipped = hook_install.ARTIFACT_CONTRACTS["pi"].source
    expected = hook_install.read_hook_version(shipped)
    older = (expected - 1) if expected else 14
    outside.write_bytes(
        f"// tortoise-hook-version: {older}\n// tortoise session\n".encode())
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(outside)

    # The fixture MUST be a state the installer refuses, or the finding (and
    # this test) rests on a false premise.
    refused = install_capture("pi", home=real_home, dry_run=True)
    assert not refused.ok and "install home" in (refused.error or ""), (
        "the fixture must be a state the installer REFUSES: "
        f"{refused.error!r}")

    msg = capture_install.assert_seam_target("pi", home=real_home)

    assert msg, "a symlinked install pointing outside $HOME passed"
    assert "older or locally edited" in msg, msg
    assert str(dst) in msg, msg
    assert f"which resolves to {outside}" in msg, msg
    assert str(shipped) in msg, msg
    # The user's step FIRST, quoting the installer's own refusal...
    assert "unlink the symlink first" in msg, msg
    assert msg.index("unlink the symlink first") < msg.index(
        "tortoise install pi"), msg
    # ...and the unconditional remedy — the pre-fix sentence — is gone.
    assert "Re-run `tortoise install pi` to replace it." not in msg, msg


def test_seam_target_assertion_names_the_unlink_step_for_a_newer_out_of_home_link(
        home, tmp_path):
    """The NEWER-branch sibling of the test above: it claims
    "`tortoise install pi` would replace it with N", which is FALSE for a
    symlinked seam the installer refuses — it cannot reach the file at all.
    Same guard, same one-line consequence.

    Mutation: emit the unconditional "would replace it with {expected}" clause
    for the NEWER branch (the pre-fix sentence — RED).
    """
    real_home = home.resolve()
    ext_dir = real_home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    outside_dir = tmp_path.resolve() / "my-repo"
    outside_dir.mkdir()
    outside = outside_dir / capture_install.PI_EXTENSION_NAME
    shipped = hook_install.ARTIFACT_CONTRACTS["pi"].source
    expected = hook_install.read_hook_version(shipped)
    newer = (expected + 1) if expected else 16
    outside.write_bytes(
        f"// tortoise-hook-version: {newer}\n// tortoise session\n".encode())
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(outside)
    assert not install_capture("pi", home=real_home, dry_run=True).ok

    msg = capture_install.assert_seam_target("pi", home=real_home)

    assert msg, "a NEWER symlinked install outside $HOME passed"
    assert "NEWER" in msg, msg
    assert "older or locally edited" not in msg, msg
    assert "unlink the symlink first" in msg, msg
    # `expected`, not `newer`: the code interpolates the SHIPPED generation, so
    # an assertion for any other number passes whatever the code does (#10241
    # review cycle 6).  For THIS fixture the sentence is unreachable anyway —
    # the link escapes, so the `refused` arm is taken — which is why the
    # reachable arm has its own test below; this one guards against the
    # pre-fix unconditional clause coming back.
    assert f"would replace it with {expected}." not in msg, msg


def test_seam_target_assertion_offers_the_replace_step_for_a_newer_in_home_seam(
        home):
    """The NEWER branch's OTHER arm: a seam the installer CAN reach.

    #10241 review cycle 6: `… would replace it with {expected}.`
    (``capture_install.py``, the non-``refused`` arm of the NEWER branch) was
    graded by NO test — the out-of-home fixture above cannot reach it (its
    link escapes, so the refusal arm always wins) and the in-home NEWER test
    asserts only the generation wording.  Flip the branch to always emit the
    refusal arm, or drop the `expected` interpolation, and the suite stayed
    green — the false PASS this file's header forbids.

    Mutation: take the `refused` arm unconditionally (RED on the
    `would replace it with` assertion) or interpolate anything but `expected`
    (RED on the same line).
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    expected = hook_install.read_hook_version(
        hook_install.ARTIFACT_CONTRACTS["pi"].source)
    newer_gen = (expected + 1) if expected else 9999
    (ext_dir / capture_install.PI_EXTENSION_NAME).write_bytes(
        f"// tortoise-hook-version: {newer_gen}\n"
        "// tortoise session capture from a newer CLI\n".encode())

    msg = capture_install.assert_seam_target("pi", home=home)

    assert msg, "a newer installed seam was reported as clean"
    assert "NEWER" in msg, msg
    # The installer ACCEPTS this path, so the remedy is the plain re-run — and
    # it must name the generation the user would be moved back to.
    assert "cannot reach it as things stand" not in msg, msg
    assert f"would replace it with {expected}." in msg, msg


def test_seam_target_assertion_read_side_default_does_not_fail_on_absence(home):
    """#10241 review: the parameter's WHOLE point is the split — absence is the
    installer's failure and the read-side caller's non-finding. The installer's
    direction is pinned elsewhere; this pins the DEFAULT, which had no test, so
    flipping it shipped green.

    Mutation: make `require_present` default to `True` (a read-side caller — the
    startup surface §7 leaves open — then hard-fails on "not installed")."""
    # No seam at all in this home.
    assert capture_install.assert_seam_target("pi", home=home) == ""
    assert capture_install.assert_seam_target(
        "pi", home=home, require_present=True) != ""


def test_seam_target_assertion_calls_a_broken_symlink_broken(home):
    """#10241 review: a DANGLING link is not "not a regular file" — it is a
    broken pointer, which the detector reports as `symlinked-artifact` with
    "remove or re-point it". Saying "not a regular file" hides the only fact
    the user needs (the load path is a dead link).

    Mutation: drop the `except FileNotFoundError` arm around the follow-stat (the
    state then falls through to the generic "cannot be resolved" sentence, so
    nothing names the dead link — RED)."""
    real_home = home.resolve()
    ext_dir = real_home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    gone = real_home / "deleted-checkout" / capture_install.PI_EXTENSION_NAME
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(gone)  # target never created

    msg = capture_install.assert_seam_target("pi", home=real_home)

    assert msg, "a broken symlink at the loaded path passed"
    assert "broken symlink" in msg, msg
    assert str(dst) in msg, msg
    assert str(gone) in msg, msg


def test_seam_target_assertion_never_claims_a_verdict_it_cannot_hash(home):
    """#10241 review: an UNREADABLE seam produced "sha256 unreadable, differs
    from …" — a "differs" verdict from a digest that was never computed — and
    the wrong remedy ("re-run install") where the detector says `not-readable`
    / "chmod it". A claim the code cannot support is the exact class this PR
    exists to remove.

    Mutation: delete the `loaded_digest is None` branch (the sentence then
    asserts "differs" and accuses the user of editing the file)."""
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores file permissions, so the read would succeed")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.write_bytes(_PI)
    os.chmod(dst, 0o000)
    try:
        msg = capture_install.assert_seam_target("pi", home=home)
    finally:
        os.chmod(dst, 0o644)

    assert msg, "an unreadable seam passed the assertion"
    assert "not readable" in msg, msg
    assert str(dst) in msg, msg
    assert "differs from" not in msg, msg
    assert "older or locally edited" not in msg, msg


def test_seam_target_assertion_reports_an_unsearchable_install_dir(home):
    """#10241 review: `exists()`/`is_symlink()` SWALLOW EACCES into `False`, so a
    mode-000 install directory made the assert answer `""` (clean) — and, under
    the installer's `require_present=True`, claim "the copy did not land" over a
    copy that landed. Presence and following are errno-discriminating stats now.

    Mutation: make the `except OSError` handler answer `""` instead of a
    sentence (an unloadable seam then reads as CLEAN, and `require_present=True`
    claims the copy did not land) — the pathlib probe this replaced raised
    EACCES on 3.12 but SWALLOWS it on 3.14, which is why the branch is now an
    explicit errno stat rather than a `try` around pathlib."""
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores directory permissions, so nothing is blocked")
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    (ext_dir / capture_install.PI_EXTENSION_NAME).write_bytes(_PI)
    os.chmod(ext_dir, 0o000)
    try:
        msg = capture_install.assert_seam_target("pi", home=home)
        msg_required = capture_install.assert_seam_target(
            "pi", home=home, require_present=True)
    finally:
        os.chmod(ext_dir, 0o755)

    assert msg, "an unsearchable install dir was reported clean"
    assert "cannot be inspected" in msg, msg
    assert str(ext_dir / capture_install.PI_EXTENSION_NAME) in msg, msg
    # ...and it must NOT claim the write did not land: it landed.
    assert msg_required, msg_required
    assert "was not written" not in msg_required, msg_required


def test_seam_target_assertion_calls_a_symlink_loop_a_loop(home):
    """#10241 review: `Path.resolve()` is non-strict and realpath BREAKS a cycle
    rather than raising, so a loop fell into the broken-symlink branch and the
    message named a path that exists ("→ …/tortoise-capture.ts, which does not
    exist" for a self-loop). A cycle is its own state (`ELOOP`).

    Mutation: drop the `errno.ELOOP` arm (the loop then falls to the generic
    "cannot be resolved" sentence, so nothing names the cycle — `assert "symlink
    LOOP" in msg` fails)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(dst)  # a self-loop

    msg = capture_install.assert_seam_target("pi", home=home)

    assert msg, "a symlink loop at the loaded path passed"
    assert "symlink LOOP" in msg, msg
    assert "broken symlink" not in msg, msg
    assert str(dst) in msg, msg


def test_seam_target_assertion_sends_a_foreign_file_to_move_aside(home):
    """#10241 review: for a file that is NOT ours, "re-run `tortoise install pi`
    to replace it" is a dead end — the installer REFUSES that state
    (`_foreign_install_refusal`), and the user is told they edited a Tortoise
    seam they never wrote. The detector's remedy (`move it aside, then re-run`)
    is the one that works.

    Mutation: drop the `_looks_like_our_script` gate (ours and foreign share the
    "older or locally edited / re-run install" sentence)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.write_text("// someone else's extension\nexport default 1\n")

    msg = capture_install.assert_seam_target("pi", home=home)

    assert msg, "a foreign file at the loaded path passed the assertion"
    assert "not a Tortoise seam" in msg, msg
    assert "Move it aside" in msg, msg
    # ...and the installer really does refuse it, so the two agree.
    assert not install_capture("pi", home=home).ok


def test_pi_install_write_failure_reports_the_actions_that_already_landed(home):
    """#10241 review: the partial-write path — the one MOST likely to have
    changed the machine — reported no actions at all, because the write-time
    `OSError` escaped `_install_pi` into `install_capture`'s catch-all, which
    returns a fresh result (`actions=()`). By then the legacy extension may be
    renamed aside and the user's own seam backed up.

    Mutation: remove the `try/except OSError` around the mutation block (the
    actions vanish and this test reds)."""
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / "tortoise-capture"
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// legacy producer\n")
    stale = _PI + b"\n// locally edited - still ours (tortoise session)\n"
    dst = ext_dir / capture_install.PI_EXTENSION_NAME
    dst.write_bytes(stale)

    real_atomic = capture_install._atomic_bytes

    def _fails_on_the_seam_write(target, data, mode):
        if target.name == capture_install.PI_EXTENSION_NAME:
            raise OSError(28, "No space left on device")
        return real_atomic(target, data, mode)

    capture_install._atomic_bytes = _fails_on_the_seam_write
    try:
        res = install_capture("pi", home=home)
    finally:
        capture_install._atomic_bytes = real_atomic

    assert not res.ok, res.actions
    assert any("disabled legacy capture extension" in a for a in res.actions), (
        res.actions)
    assert any("backed up" in a for a in res.actions), res.actions
    assert "NOT fully installed" in res.error, res.error
    # The state those actions describe really is on disk: the legacy directory
    # WAS moved aside. Its entry point is deliberately NOT retired yet — the
    # write that would have replaced it failed, so retiring it here would leave
    # the box with NO capture producer at all (#14342 review round 2). The
    # rename alone stops nothing, because a dot-prefixed directory is still
    # loaded by Pi; that is exactly why it is the safe early step.
    assert (ext_dir / capture_install.PI_DISABLED_DIRNAME / "index.ts").exists(), (
        "a failed install stopped capturing: it retired the only working "
        "producer before the replacement was verified")
    # Capture still works after the failed install: the pre-existing (stale but
    # real) seam is untouched, AND the legacy producer is still loaded — the
    # rename stopped nothing. That is the ordering property, read end to end.
    assert set(_registered_producers(ext_dir)) == {
        capture_install.PI_EXTENSION_NAME,
        f"{capture_install.PI_DISABLED_DIRNAME}/index.ts",
    }, (
        f"capture stopped on a failed install — loaded producers: "
        f"{_registered_producers(ext_dir)}")
    assert (ext_dir / (capture_install.PI_EXTENSION_NAME + ".bak")).exists()


def test_pi_install_write_failure_that_landed_nothing_says_so(home, monkeypatch):
    """#10241 review: the ZERO-action write failure is the COMMON shape, not an
    edge — a virgin home (no legacy ``tortoise-capture/``, no ``dst``) whose
    target is full or immutable reaches the seam write as this run's FIRST
    mutation, so ``actions == ()``. The message nevertheless read "… is NOT
    fully installed, and the 0 action(s) above DID land": a sentence about
    nothing, in the one report whose whole job is never to claim more than it
    can support. It must say plainly that nothing was written.

    Mutation: interpolate ``len(actions)`` unconditionally again (the
    "nothing was written" arm disappears, so both prose assertions red)."""
    # A VIRGIN home: nothing to back up and no legacy extension to disable, so
    # the seam write is this install's first — and failing — mutation.
    ext_dir = home / ".pi" / "agent" / "extensions"
    assert not ext_dir.exists(), "the fixture must start virgin"

    real_atomic = capture_install._atomic_bytes

    def _fails_on_the_seam_write(target, data, mode):
        if target.name == capture_install.PI_EXTENSION_NAME:
            raise OSError(28, "No space left on device")
        return real_atomic(target, data, mode)

    monkeypatch.setattr(capture_install, "_atomic_bytes",
                        _fails_on_the_seam_write)
    res = install_capture("pi", home=home)

    assert not res.ok
    assert res.actions == (), res.actions
    assert "No space left on device" in res.error, res.error
    assert "nothing was written" in res.error, res.error
    assert "0 action(s)" not in res.error, res.error
    assert "NOT fully installed" not in res.error, res.error
    # ...and it really is virgin: the failure landed no state at all.
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists()
    assert not list(ext_dir.glob("*.tortoise-tmp"))


def test_pi_install_failure_still_reports_the_writes_that_landed(home, capsys):
    """#10241 review: a FAILED install may still have written state — the
    backup of the user's own seam, the legacy directory renamed aside. The CLI
    must print those action lines beside the failure, or the user is told
    "FAILED" while their machine was modified and cannot find the backup.

    Mutation: move the `for action in result.actions` loop back below the
    `if not result.ok` short-circuit in `__main__._install_capture_seam` (only
    the FAILED line prints)."""
    from types import SimpleNamespace

    from tortoise import __main__ as cli
    from tortoise.capture_install import InstallResult

    def _stub(*_args, **_kwargs):
        return InstallResult(
            "pi", changed=True,
            actions=("backed up /x/tortoise-capture.ts → /x/tortoise-capture.ts.bak",),
            error="the file pi LOADS is not the file this repo SHIPS: …")

    args = SimpleNamespace(harness="pi", dir=str(home), dry_run=False)
    rc = cli._install_capture_seam(args, _stub)

    captured = capsys.readouterr()
    assert rc == 1
    assert "backed up" in captured.out, captured.out
    assert "Capture install FAILED for pi" in captured.err, captured.err


def test_hooks_upgrade_failure_still_reports_the_writes_that_landed(home, capsys,
                                                                   monkeypatch):
    """`InstallResult` states ONE contract for BOTH CLI renderers (#10241): a
    FAILED repair may already have written state (a `.bak` of the user's own
    seam, a legacy extension renamed aside), so its actions are printed beside
    the failure. Only the `tortoise install` half was pinned, so a future edit
    could drop the `hooks upgrade` half and ship green — which is the very
    class this rule exists to close (two renderers shipped the same defect).

    Mutation: delete the `for action in result.actions` loop above
    `if not result.ok` in `__main__._upgrade_artifact_seam` (only the error
    line prints, so `"backed up" in captured.out` reds)."""
    from types import SimpleNamespace

    from tortoise import __main__ as cli
    from tortoise import capture_install as ci
    from tortoise.capture_install import InstallResult

    def _stub(*_args, **_kwargs):
        return InstallResult(
            "pi", changed=True,
            actions=("backed up /x/tortoise-capture.ts → /x/tortoise-capture.ts.bak",),
            error="the file pi LOADS is not the file this repo SHIPS: …")

    # `_upgrade_artifact_seam` imports the installer INSIDE the call, so patching
    # the module attribute is what the call site resolves — no CLI fixture needed.
    monkeypatch.setattr(ci, "install_capture", _stub)
    rc = cli._upgrade_artifact_seam(
        SimpleNamespace(harness="pi", dry_run=False), home, home)

    captured = capsys.readouterr()
    assert rc == 1
    assert "backed up" in captured.out, captured.out
    assert "not the file this repo SHIPS" in captured.err, captured.err
    # The success sentence must not appear on the failure path.
    assert "upgraded." not in captured.out, captured.out


# ── codex: the artifact + the $CODEX_HOME registration (#3818) ──────────


def _codex_json(home: Path) -> dict:
    return json.loads((home / ".codex" / "hooks.json").read_text())


def _codex_commands(home: Path) -> list[str]:
    entries = _codex_json(home)["hooks"][capture_install.CODEX_EVENT]
    return [h["command"] for e in entries for h in e.get("hooks", [])]


def _codex_session_end_entries(*roots: Path) -> list[dict]:
    """Every ``SessionEnd`` capture entry under ``roots``, wherever the
    installer actually wrote it — so a mutation that resolves the root wrongly
    REDs on the assertion (a relative command / a duplicate), not on a
    hard-coded path the test happened to guess."""
    entries: list[dict] = []
    for root in roots:
        if not root.exists():
            continue
        for hooks_json in sorted(root.rglob("hooks.json")):
            data = json.loads(hooks_json.read_text())
            entries.extend((data.get("hooks") or {}).get(
                capture_install.CODEX_EVENT) or [])
    return entries


def _codex_session_end_commands(*roots: Path) -> list[str]:
    return [h["command"] for e in _codex_session_end_entries(*roots)
            for h in e.get("hooks", [])]


def _cli_env(home: Path, codex_home: str) -> dict:
    return {
        **os.environ,
        "HOME": str(home),
        "CODEX_HOME": codex_home,
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }


def _resolved_codex_root(home: Path, codex_home: str) -> Path:
    return (home / ".codex") if codex_home.startswith("~") else (home / codex_home)


def test_codex_install_writes_the_hook_and_merges_the_absolute_command(home):
    """The Codex seam: the shipped hook into ``$CODEX_HOME/hooks/`` (0755) and
    a ``SessionEnd`` registration in ``$CODEX_HOME/hooks.json`` whose command
    is the script's ABSOLUTE path.

    Mutation: register a relative command (Codex runs the hook from the
    session's cwd, so it never resolves) — this REDs."""
    res = install_capture("codex", home=home)

    assert res.ok, res.error
    installed = home / ".codex" / "hooks" / capture_install.CODEX_SCRIPT_NAME
    assert installed.read_bytes() == (
        _REPO_ROOT / "tortoise" / "codex-hooks" / "session-end.sh").read_bytes()
    assert installed.stat().st_mode & stat.S_IXUSR
    assert _codex_commands(home) == [str(installed)], _codex_json(home)
    assert os.path.isabs(_codex_commands(home)[0])


def test_codex_install_honors_codex_home(tmp_path, monkeypatch):
    """Codex's whole config tree moves with ``$CODEX_HOME`` — an install that
    ignored it would register the hook in a file Codex never reads on every
    non-default setup.

    Mutation: resolve ``~/.codex`` unconditionally — this REDs."""
    home = tmp_path / "home"
    codex_home = tmp_path / "elsewhere"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    res = install_capture("codex", home=home)

    assert res.ok, res.error
    assert (codex_home / "hooks.json").is_file()
    assert (codex_home / "hooks" / capture_install.CODEX_SCRIPT_NAME).is_file()
    assert not (home / ".codex").exists()


@pytest.mark.parametrize("codex_home", [None, "", "   ", "relcodex", "~/.codex"])
def test_codex_default_root_is_absolute_and_expanded(tmp_path, monkeypatch,
                                                     codex_home):
    """The ONE ``$CODEX_HOME`` resolver always returns an ABSOLUTE, expanded
    root — the layout's ``absolute_command`` invariant cannot hold otherwise.

    Verbatim, ``CODEX_HOME=relcodex`` registered ``relcodex/hooks/...``
    (Codex resolves it against the SESSION cwd — a silent no-capture) and a
    literal ``CODEX_HOME=~/.codex`` (a tilde written into a config file is
    never shell-expanded) made a literal ``~`` directory.  ``status`` then
    double-prepended the relative root, never recognized our own registration,
    and every reinstall appended a duplicate.

    Mutation: return ``Path(env)`` / ``home / default`` verbatim — the
    relative and tilde cases are non-absolute and this REDs."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))  # hermetic `~` expansion
    if codex_home is None:
        monkeypatch.delenv("CODEX_HOME", raising=False)
    else:
        monkeypatch.setenv("CODEX_HOME", codex_home)
    layout = hook_install.get_layout("codex")

    root = hook_install.default_root(layout, home)

    assert root == {
        None: home / ".codex",
        "": home / ".codex",
        "   ": home / ".codex",
        "relcodex": home / "relcodex",
        "~/.codex": home / ".codex",
    }[codex_home], codex_home
    assert root.is_absolute(), root


@pytest.mark.parametrize("codex_home", ["relcodex", "~/.codex"])
def test_codex_relative_or_tilde_codex_home_registers_absolute_and_status_clean(
        tmp_path, codex_home):
    """A relative or literal-tilde ``$CODEX_HOME`` still registers the script's
    ABSOLUTE path, and ``status`` recognizes that same registration in the same
    run (exit 0, not ``missing-hook-entry``).

    Mutation: resolve ``$CODEX_HOME`` verbatim — the registered command is not
    absolute and ``status`` double-prepends the root, exits 1 with
    ``missing-hook-entry``, and this REDs."""
    root = tmp_path / "proj"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    env = _cli_env(home, codex_home)
    resolved = _resolved_codex_root(home, codex_home)

    r = _run(("install", "codex", "--dir", str(root)), env, root)

    assert r.returncode == 0, r.stdout + r.stderr
    registered = _codex_session_end_commands(home, root)
    assert registered == [
        str(resolved / "hooks" / capture_install.CODEX_SCRIPT_NAME)], registered
    assert os.path.isabs(registered[0]), registered
    s = _run(("hooks", "status", "--harness", "codex"), env, root)
    assert s.returncode == 0, s.stdout + s.stderr
    assert "are current" in s.stdout, s.stdout


@pytest.mark.parametrize("codex_home", ["relcodex", "~/.codex"])
def test_codex_reinstall_with_a_relative_or_tilde_codex_home_does_not_duplicate(
        tmp_path, codex_home):
    """Installing twice from a relative or literal-tilde ``$CODEX_HOME``
    leaves ONE ``SessionEnd`` registration.

    Mutation: resolve ``$CODEX_HOME`` verbatim — ``status`` does not recognize
    our own (relative) registration, so the second install appends a second
    entry and the count grows → this REDs."""
    root = tmp_path / "proj"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    env = _cli_env(home, codex_home)
    resolved = _resolved_codex_root(home, codex_home)

    for _ in range(2):
        r = _run(("install", "codex", "--dir", str(root)), env, root)
        assert r.returncode == 0, r.stdout + r.stderr

    entries = _codex_session_end_entries(home, root)
    assert len(entries) == 1, entries
    commands = _codex_session_end_commands(home, root)
    assert commands == [
        str(resolved / "hooks" / capture_install.CODEX_SCRIPT_NAME)], commands


def test_codex_install_is_home_scoped_not_project_scoped(tmp_path):
    """VERIFIED LIVE (Codex CLI 0.154.0, #3818): only ``$CODEX_HOME/hooks.json``
    is a hook source — a project-local ``<repo>/.codex/hooks.json`` fires
    nothing (with or without project trust). The installer must therefore
    write HOME-scoped even when a project ``root`` is supplied.

    Mutation: write the registration into ``root/.codex/hooks.json`` — the
    install reports success while Codex never reads it, and this REDs."""
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    home.mkdir()
    proj.mkdir()

    res = install_capture("codex", root=proj, home=home)

    assert res.ok, res.error
    assert (home / ".codex" / "hooks.json").is_file()
    assert not (proj / ".codex").exists(), (
        "the capture seam must not be written to the dead project-local path")


def test_codex_install_is_a_clean_no_op_on_rerun(home):
    """Re-running is the upgrade path and must be a byte-level no-op.

    Mutation: append the registration unconditionally (a second run then
    emits a duplicate ``SessionEnd`` entry)."""
    assert install_capture("codex", home=home).ok
    json_path = home / ".codex" / "hooks.json"
    script = home / ".codex" / "hooks" / capture_install.CODEX_SCRIPT_NAME
    before = (json_path.stat().st_mtime_ns, script.stat().st_mtime_ns)

    again = install_capture("codex", home=home)

    assert again.ok and again.changed is False, again.actions
    assert (json_path.stat().st_mtime_ns, script.stat().st_mtime_ns) == before
    assert len(_codex_commands(home)) == 1, _codex_json(home)


def test_codex_install_preserves_foreign_keys_events_and_hooks(home):
    """Merge, never overwrite: an unrelated top-level key, another event, and
    a foreign hook in the SAME ``SessionEnd`` list all survive.

    Mutation: write the document wholesale (the foreign hook is lost)."""
    doc = {
        "model": "gpt-5.6-terra",
        "hooks": {
            "PermissionRequest": [{"hooks": [
                {"type": "command", "command": "/bin/other"}]}],
            "SessionEnd": [{"hooks": [
                {"type": "command", "command": "/bin/other-end"}]}],
        },
    }
    path = home / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc))

    assert install_capture("codex", home=home).ok

    merged = _codex_json(home)
    assert merged["model"] == "gpt-5.6-terra"
    assert merged["hooks"]["PermissionRequest"][0]["hooks"][0]["command"] \
        == "/bin/other"
    assert "/bin/other-end" in _codex_commands(home)
    assert len(_codex_commands(home)) == 2, merged


def test_codex_install_repairs_a_stale_relative_command_in_place(home):
    """A registration of ours whose command is relative/stale must be repaired
    to the absolute path, not left as a silent no-capture.

    Mutation: skip the repair loop in ``merge_codex_capture_hooks`` — the
    stale command survives and this REDs."""
    script = home / ".codex" / "hooks" / capture_install.CODEX_SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_bytes((_REPO_ROOT / "tortoise" / "codex-hooks"
                        / "session-end.sh").read_bytes())
    (home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {
        capture_install.CODEX_EVENT: [{"hooks": [{
            "type": "command",
            "command": f"hooks/{capture_install.CODEX_SCRIPT_NAME}"}]}],
    }}))

    assert install_capture("codex", home=home).ok

    assert _codex_commands(home) == [str(script)], _codex_json(home)


def test_codex_install_refuses_a_foreign_script_and_keeps_it(home):
    """A foreign file at OUR script path is another product's — refuse whole,
    never clobber.

    Mutation: write through the foreign file (it is destroyed while the
    install reports success)."""
    script = home / ".codex" / "hooks" / capture_install.CODEX_SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n# someone else's hook\nexit 0\n")

    res = install_capture("codex", home=home)

    assert not res.ok and "does not look like a Tortoise artifact" in res.error
    assert "someone else's hook" in script.read_text()


def test_codex_install_refuses_invalid_hooks_json(home):
    """An unparsable ``hooks.json`` must never be clobbered.

    Mutation: fall back to ``{}`` on a parse error — the user's file is
    destroyed and this REDs."""
    path = home / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")

    res = install_capture("codex", home=home)

    assert not res.ok and "not valid JSON" in res.error
    assert path.read_text() == "{ not json"


def test_codex_dry_run_writes_nothing(tmp_path):
    """``--dry-run`` is write-free.

    Mutation: drop the ``dry_run`` gate on the script/settings writes — files
    appear on disk and this REDs."""
    home = tmp_path / "home"
    home.mkdir()

    res = install_capture("codex", home=home, dry_run=True)

    assert res.ok, res.error
    assert res.changed is True
    assert not (home / ".codex").exists()


def test_codex_install_then_status_is_clean_and_upgrade_is_a_no_op(home):
    """The Codex seam ships the SAME version-marker/settings contract as
    Claude, so it is covered by the layout registry — not an install-only
    fork: `detect_install` reads the produced state as current and
    `upgrade_install` changes nothing.

    Mutation: drop the codex entry from `hook_install.HARNESS_LAYOUTS` —
    `get_layout("codex")` raises `unknown harness 'codex'`, so a stale
    installed hook is never flagged or repaired, and this REDs."""
    layout = hook_install.get_layout("codex")
    # The contract must be READABLE, not a particular generation: a literal
    # here (this asserted ``== 1`` until #4544) goes stale silently on every
    # deliberate install-contract bump — which is how this branch left two red
    # assertions behind. Readability still REDs on the mutation the docstring
    # names, and also if the marker is dropped or the layout's scripts disagree
    # (`contract_version` -> ``None``). The shipped GENERATIONS are pinned
    # deliberately, once, by `test_shipped_install_contract_generations`.
    assert hook_install.contract_version(layout) is not None, (
        "the shipped codex hook carries no readable install contract")

    res = install_capture("codex", home=home)
    assert res.ok, res.error
    codex_root = capture_install.codex_home(home)

    assert hook_install.detect_install(codex_root, "codex") == [], (
        "the installer produced state the drift detector calls drifted")
    upgrade = hook_install.upgrade_install(codex_root, "codex")
    assert upgrade.refused is None, upgrade.refused
    assert upgrade.actions == [], (
        f"upgrade was not a no-op on a fresh install: {upgrade.actions}")

    again = install_capture("codex", home=home)
    assert again.ok and again.changed is False, (
        "re-installing over a status-current install was not a clean no-op")


def test_codex_hooks_status_reports_the_install_as_current(cli):
    """`tortoise hooks status --harness codex` names the harness instead of
    rejecting it, and reads a fresh install as current.

    Mutation: remove the codex layout — the CLI exits 1 with `unknown harness
    'codex'` and this REDs."""
    run, _root, home = cli
    assert install_capture("codex", home=home).ok

    r = run("hooks", "status", "--harness", "codex",
            "--dir", str(capture_install.codex_home(home)))

    assert r.returncode == 0, r.stderr
    assert "unknown harness" not in (r.stdout + r.stderr), r.stderr
    assert "are current" in r.stdout, r.stdout


def test_codex_hooks_status_defaults_to_codex_home_not_the_cwd(cli):
    """With NO ``--dir``, `tortoise hooks status --harness codex` resolves its
    root from ``$CODEX_HOME`` (here ``$HOME/.codex``) — the only path Codex
    reads — not the cwd.

    Mutation: resolve the default root from the cwd (``--dir .``) → the check
    lands on a path with no install, reports ``missing-script`` +
    ``missing-hook-entry``, and exits 1 → this REDs."""
    run, root, home = cli
    assert install_capture("codex", home=home).ok
    codex_root = capture_install.codex_home(home)

    r = run("hooks", "status", "--harness", "codex")  # no --dir

    assert r.returncode == 0, r.stdout + r.stderr
    assert "are current" in r.stdout, r.stdout
    assert str(codex_root) in r.stdout, r.stdout
    # the dead project-local path Codex never reads was not inspected
    assert not (root / "hooks.json").exists()


def test_codex_hooks_upgrade_defaults_to_codex_home_not_the_cwd(cli):
    """With NO ``--dir``, `tortoise hooks upgrade --harness codex` writes into
    ``$CODEX_HOME`` — the script plus an ABSOLUTE registration — and leaves the
    dead project-local path untouched.

    Mutation: resolve the default root from the cwd (``--dir .``) → the
    upgrade writes ``<cwd>/hooks.json`` and ``<cwd>/hooks/`` with a RELATIVE
    command, prints ``upgraded.``, and the real ``$CODEX_HOME/hooks.json`` is
    never created → this REDs (the #3818 silent no-capture)."""
    run, root, home = cli
    codex_root = capture_install.codex_home(home)
    assert not codex_root.exists()

    r = run("hooks", "upgrade", "--harness", "codex")  # no --dir

    assert r.returncode == 0, r.stdout + r.stderr
    installed = codex_root / "hooks" / capture_install.CODEX_SCRIPT_NAME
    assert installed.is_file(), r.stdout + r.stderr
    assert _codex_commands(home) == [str(installed)], _codex_json(home)
    assert os.path.isabs(_codex_commands(home)[0])
    # nothing landed in the dead cwd path the old default wrote into
    assert not (root / "hooks.json").exists(), r.stdout
    assert not (root / "hooks").exists(), r.stdout


@pytest.mark.parametrize("hooks_cmd", ["status", "upgrade"])
@pytest.mark.parametrize(
    ("home", "expected"),
    [
        # A RELATIVE `$HOME`: `Path.home()` returns it VERBATIM, and
        # `default_root` refuses it as a `ValueError`.
        ("relhome", "cannot resolve an absolute install root"),
        # NOTE: an EMPTY `$HOME` is deliberately NOT in this matrix. It does
        # not reach the root resolver at all: `Path.home()` yields `/`, which
        # is absolute, so `default_root` returns `/.codex` and the refusal
        # comes LATER from the writability preflight (a DIFFERENT refusal with
        # a different message). Pinning it here would assert the wrong
        # mechanism — and on a machine that can write `/.codex` it would not
        # refuse at all. The same reasoning applies to an UNSET `$HOME`, which
        # falls back to the passwd entry and resolves normally.
        # A literal `~` / `~/x`: the expansion is a no-op, so `Path.home()`
        # ITSELF raises `RuntimeError("Could not determine home directory.")`.
        ("~", "Could not determine home directory."),
        ("~/x", "Could not determine home directory."),
    ],
)
def test_codex_hooks_refuses_an_unresolvable_home_as_a_populated_error(
        tmp_path, hooks_cmd, home, expected):
    """An unresolvable ``HOME`` leaves the capture root with no absolute base;
    the refusal must reach the CLI as a populated message plus a non-zero
    exit, exactly like every other refusal in this command — never an
    uncaught traceback.  ``_cmd_hooks`` is shared by BOTH ``hooks status``
    and ``hooks upgrade``, and it evaluated the root outside any try/except
    (#4024 P2-1).

    The matrix spans BOTH members of the raise-set, which is why the boundary
    is a catch-all rather than an enumeration:

    * ``relhome`` — ``Path.home()`` returns a NON-absolute value
      VERBATIM and ``default_root`` refuses it with a ``ValueError``.
    * ``~`` and ``~/x`` — ``Path.home()`` itself RAISES ``RuntimeError``:
      ``pathlib`` refuses when the ``~`` expansion is a no-op.  An earlier
      revision asserted "``Path.home()`` returns it verbatim — it does NOT
      raise", which is true of ``relhome`` and FALSE of ``~`` — and that
      false generalisation is exactly what let the ``RuntimeError`` escape an
      ``except ValueError`` boundary.

    Mutation: restore the enumerated ``except ValueError`` around the root
    resolution — the ``relhome`` cases stay green while the
    ``~``/``~/x`` cases RED with the raw ``RuntimeError`` traceback."""
    cwd = tmp_path / "proj"
    cwd.mkdir()
    env = {
        **os.environ,
        "HOME": home,
        "CODEX_HOME": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    r = _run(("hooks", hooks_cmd, "--harness", "codex"), env, cwd)

    assert r.returncode != 0, (r.returncode, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    # a populated refusal, not a bare exit — with the repair path.
    assert expected in r.stderr, r.stderr
    assert "to repair" in r.stderr, r.stderr
    # the refusal is read-only: nothing was written into a relative root.
    assert not (cwd / "relhome").exists(), r.stdout + r.stderr


@pytest.mark.parametrize("hooks_cmd", ["status", "upgrade"])
@pytest.mark.parametrize("home", ["~", "~/x"])
def test_hooks_claude_also_survives_an_unresolvable_home(
        tmp_path, hooks_cmd, home):
    """``_P.home()`` is evaluated BEFORE ``default_root``'s early
    ``return Path('.')`` for the project-scoped Claude layout, so the raising
    ``HOME`` reaches ``--harness claude`` too and the SAME boundary must catch
    it.  A fix scoped to the codex arm, or placed around only the
    ``default_root`` call, leaves this RED.

    Mutation: evaluate ``_P.home()`` outside the guarded region, or guard the
    codex arm only — this prints the raw ``RuntimeError`` traceback."""
    cwd = tmp_path / "proj"
    cwd.mkdir()
    env = {
        **os.environ,
        "HOME": home,
        "CODEX_HOME": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    r = _run(("hooks", hooks_cmd, "--harness", "claude"), env, cwd)

    assert r.returncode != 0, (r.returncode, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "Could not determine home directory." in r.stderr, r.stderr
    assert "to repair" in r.stderr, r.stderr


@pytest.mark.parametrize(
    ("hooks_cmd", "currency"),
    [("status", "are current"), ("upgrade", "already current")],
)
@pytest.mark.parametrize("harness", ["codex", "claude", "cursor"])
@pytest.mark.parametrize("home", ["~", "~/x"])
def test_explicit_dir_keeps_an_unresolvable_home_irrelevant(
        tmp_path, harness, hooks_cmd, home, currency):
    """An explicit ``--dir`` makes ``HOME`` irrelevant, so an unresolvable
    ``HOME`` must NOT abort a ``hooks status`` / ``hooks upgrade`` that names a
    valid absolute install root.  The refusal in the sibling tests above comes
    from ``_P.home()`` RAISING; evaluating it ABOVE the ``explicit_dir``
    ternary (the 145260bb1 form) aborts a ``--dir`` inspect/repair that had no
    need to consult ``HOME`` at all, returning a false refusal (rc=1).  This
    test observes BOTH sides of that boundary: WITH ``--dir`` the command
    succeeds, WITHOUT ``--dir`` the SAME ``HOME`` refuses cleanly — so the
    happy path is meaningful rather than merely optimistic.

    The no-``--dir`` half duplicates the sibling coverage
    (``test_codex_hooks_refuses_an_unresolvable_home_as_a_populated_error`` and
    ``test_hooks_claude_also_survives_an_unresolvable_home``); it is asserted
    here too so the pair reads as one boundary rather than two disconnected
    tests.

    Claude's asymmetry is encoded, not fought: the Claude layout is
    project-scoped, so ``default_root`` ignores ``home`` and only the RAISING
    homes (``~``/``~/x``) — the matrix here — reach it; a RELATIVE ``HOME`` is
    not a Claude refusal by design and is deliberately NOT asserted.

    Mutation (VERIFIED RED): re-hoist ``home = _P.home()`` above the
    ``explicit_dir`` ternary — ``default_root(layout, home)`` then never
    receives an unraised ``HOME``, and every ``--dir`` case here REDs on
    ``returncode == 0`` with a ``RuntimeError`` refusal (the #4024 P2-1 gap:
    no test covered ``--dir`` plus an unresolvable ``HOME``)."""
    proj = tmp_path / "proj"
    proj.mkdir()
    install_home = tmp_path / "installhome"
    install_home.mkdir()

    # A CURRENT seam at an ABSOLUTE dir, so the ``--dir`` invocation has
    # something valid to inspect (status: current; upgrade: nothing to do).
    if harness == "codex":
        assert install_capture("codex", home=install_home).ok
        abs_dir = capture_install.codex_home(install_home)
    elif harness == "cursor":
        # #3819: cursor is HOME-scoped too — the same boundary must hold.
        assert install_capture("cursor", home=install_home).ok
        abs_dir = capture_install.cursor_home(install_home)
    else:
        assert install_capture("claude", root=proj).ok
        abs_dir = proj

    env = {
        **os.environ,
        "HOME": home,
        "CODEX_HOME": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    # WITH ``--dir``: HOME is irrelevant — the explicit absolute root is
    # valid, so the command succeeds and reports the normal currency sentence.
    with_dir = _run(
        ("hooks", hooks_cmd, "--harness", harness, "--dir", str(abs_dir)),
        env, proj)
    assert with_dir.returncode == 0, (
        with_dir.returncode, with_dir.stdout, with_dir.stderr)
    assert currency in with_dir.stdout, with_dir.stdout + with_dir.stderr
    assert "Traceback" not in with_dir.stderr, with_dir.stderr

    # WITHOUT ``--dir``: the same HOME refuses cleanly (populated message, no
    # traceback) — the other side of the boundary.
    without_dir = _run(("hooks", hooks_cmd, "--harness", harness), env, proj)
    assert without_dir.returncode != 0, (
        without_dir.returncode, without_dir.stdout, without_dir.stderr)
    assert "Traceback" not in without_dir.stderr, without_dir.stderr
    assert "Could not determine home directory." in without_dir.stderr, (
        without_dir.stderr)
    assert "to repair" in without_dir.stderr, without_dir.stderr


# ── cursor: the artifact + the ~/.cursor registration (#3819) ───────────


def _cursor_json(home: Path) -> dict:
    return json.loads((home / ".cursor" / "hooks.json").read_text())


def _cursor_entries(home: Path) -> list[dict]:
    return _cursor_json(home)["hooks"][capture_install.CURSOR_EVENT]


def _cursor_commands(home: Path) -> list[str]:
    return [e["command"] for e in _cursor_entries(home)
            if isinstance(e.get("command"), str)]


def _cursor_session_end_entries(*roots: Path) -> list[dict]:
    """Every ``sessionEnd`` capture entry under ``roots``, wherever the
    installer actually wrote it — so a mutation that resolves the root wrongly
    REDs on the assertion, not on a hard-coded path the test guessed."""
    entries: list[dict] = []
    for root in roots:
        if not root.exists():
            continue
        for hooks_json in sorted(root.rglob("hooks.json")):
            data = json.loads(hooks_json.read_text())
            entries.extend((data.get("hooks") or {}).get(
                capture_install.CURSOR_EVENT) or [])
    return entries


def _cursor_session_end_commands(*roots: Path) -> list[str]:
    return [e["command"] for e in _cursor_session_end_entries(*roots)
            if isinstance(e.get("command"), str)]


def test_cursor_install_writes_the_hook_and_merges_the_absolute_command(home):
    """The Cursor seam: the shipped hook into ``~/.cursor/hooks/`` (0755)
    and a ``sessionEnd`` registration in ``~/.cursor/hooks.json`` whose
    command is the script's ABSOLUTE path.

    Mutation: register a relative command (Cursor runs the hook from its own
    cwd, so it never resolves) — this REDs."""
    res = install_capture("cursor", home=home)

    assert res.ok, res.error
    installed = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    assert installed.read_bytes() == (
        _REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh").read_bytes()
    assert installed.stat().st_mode & stat.S_IXUSR
    assert _cursor_commands(home) == [str(installed)], _cursor_json(home)
    assert os.path.isabs(_cursor_commands(home)[0])


def test_cursor_entry_is_flat_not_nested(home):
    """Cursor's ``.cursor/hooks.json`` entry is a FLAT script object. Its own
    validator requires a string ``command`` on the entry itself; a nested
    ``{"hooks": [...]}`` group FAILS validation and invalidates the WHOLE
    file, so Cursor loads NO hooks — a silent no-capture.

    Mutation: emit the Claude/Codex nested matcher-group shape (drop
    ``flat_entry`` from the cursor layout) — this REDs."""
    assert install_capture("cursor", home=home).ok

    doc = _cursor_json(home)
    # Cursor's validator REQUIRES a positive-integer `version` on the
    # document.  Without it Cursor logs `Invalid user config: Config version
    # must be a number`, rejects the WHOLE file and loads NO hooks — the
    # install prints success and captures nothing (verified live, #3819).
    assert doc.get("version") == 1, doc
    entry = _cursor_entries(home)[0]
    assert isinstance(entry.get("command"), str), entry
    assert "hooks" not in entry, (
        f"a nested matcher group would be rejected by Cursor: {entry}")
    assert "matcher" not in entry, entry
    assert entry.get("type") in (None, "command"), entry


def test_cursor_install_writes_the_version_key_cursor_requires(home):
    """Cursor's `hooks.json` needs a positive-integer `version`; without it the
    WHOLE file is rejected and no hook fires.  `install` must emit it and
    `hooks status` must report a MISSING one as blocking drift.

    Mutation: drop the `version` set in `_merge_capture_hooks` — the fresh
    install has no version and this REDs; drop the version finding in
    `_settings_findings` — the stale-install half REDs."""
    assert install_capture("cursor", home=home).ok
    root = capture_install.cursor_home(home)
    assert _cursor_json(home)["version"] == 1
    assert hook_install.detect_install(root, "cursor") == []

    # A file missing `version` (e.g. one an earlier buggy install wrote) is
    # flagged blocking and repaired by `upgrade`.
    doc = _cursor_json(home)
    del doc["version"]
    (home / ".cursor" / "hooks.json").write_text(json.dumps(doc))
    findings = hook_install.detect_install(root, "cursor")
    assert any(f.kind == "settings-invalid-version" and f.blocking
               for f in findings), findings

    result = hook_install.upgrade_install(root, "cursor")
    assert result.ok, result.refused
    assert _cursor_json(home)["version"] == 1
    assert hook_install.detect_install(root, "cursor") == []


def test_cursor_install_refuses_a_nested_session_end_entry(home):
    """A nested matcher group under a flat event makes Cursor reject the WHOLE
    file, so the merge must REFUSE rather than append a flat duplicate beside
    it (the mixed list is the invalid shape).

    Mutation: drop the `_flat_entry_is_harness_valid` guard in
    `_merge_capture_hooks` — the installer appends beside the nested entry,
    prints success, and this REDs."""
    script = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {capture_install.CURSOR_EVENT: [{"hooks": [{
            "type": "command", "command": str(script)}]}]},
    }))

    res = install_capture("cursor", home=home)

    assert not res.ok, res.actions
    assert "Cursor" in res.error and "manual" in res.error, res.error


def test_cursor_install_refuses_a_document_cursor_would_reject(home):
    """Cursor's validator iterates EVERY event and rejects the WHOLE file on an
    unknown step, a non-list event, or any unparseable entry — including under
    an event we do not merge.  The refusal must be whole-document, not scoped
    to ``sessionEnd``.

    Mutation: check only ``spec.event`` (the nested-entry-only guard) — an
    invalid entry under another event installs "successfully" and this REDs."""
    (home / ".cursor").mkdir(parents=True)
    path = home / ".cursor" / "hooks.json"
    # (a) an unparseable entry under a DIFFERENT event
    path.write_text(json.dumps({"version": 1, "hooks": {
        "afterFileEdit": [{"hooks": [{"type": "command", "command": "/x"}]}],
    }}))
    res = install_capture("cursor", home=home)
    assert not res.ok, res.actions
    assert "afterFileEdit" in res.error, res.error

    # (b) an unknown event key
    path.write_text(json.dumps({"version": 1, "hooks": {
        "notARealStep": [{"command": "/bin/other"}],
    }}))
    res = install_capture("cursor", home=home)
    assert not res.ok, res.actions
    assert "unknown hook type" in res.error, res.error

    # (c) a field Cursor's validator rejects (a non-numeric timeout)
    path.write_text(json.dumps({"version": 1, "hooks": {
        "sessionEnd": [{"command": "/bin/other", "timeout": "30s"}],
    }}))
    res = install_capture("cursor", home=home)
    assert not res.ok, res.actions
    assert "sessionEnd" in res.error, res.error


def test_cursor_hooks_status_calls_a_malformed_entry_a_manual_fix(home):
    """`hooks status` must NOT recommend `upgrade` for a malformed flat entry —
    `upgrade` refuses on it, so the hint would point at a command that refuses.
    `settings-unreadable-entry` belongs in the manual-fix set.

    Mutation: drop `settings-unreadable-entry` from the `_manual` frozenset —
    status recommends `hooks upgrade` and this REDs."""
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "hooks.json").write_text(json.dumps(
        {"version": 1, "hooks": {capture_install.CURSOR_EVENT: [
            {"hooks": [{"type": "command", "command": "/x"}]}]}}))

    r = _run(("hooks", "status", "--harness", "cursor",
              "--dir", str(capture_install.cursor_home(home))),
             {**os.environ, "HOME": str(home), "TORTOISE_DB_URI": "",
              "TORTOISE_SECRET_PEPPER": "test-static-pepper"}, home)

    assert r.returncode != 0, r.stdout
    assert "manual fix" in r.stdout, r.stdout
    assert "hooks upgrade" not in r.stdout, r.stdout


def test_cursor_flat_validator_matches_cursor_null_and_float_semantics():
    """Cursor's validator uses presence (``e.field !== void 0``) then
    ``typeof``, so an explicit JSON ``null`` on matcher/timeout/failClosed/
    model is REJECTED, while ``loop_limit: null`` and an integral ``version``
    (``1.0`` — ``Number.isInteger(1.0)`` is true) are valid.

    Mutation: test with ``is not None`` (conflating JSON null with absent) —
    the null cases are accepted and this REDs; test version with
    ``isinstance(int)`` — ``1.0`` is rejected and this REDs."""
    from tortoise.hook_install import (  # noqa: I001
        _flat_entry_is_harness_valid, _is_positive_int_value)
    assert _flat_entry_is_harness_valid({"command": "/bin/other"})
    assert _flat_entry_is_harness_valid({"command": "/bin/other",
                                         "timeout": 30})
    assert _flat_entry_is_harness_valid({"command": "/bin/other",
                                         "loop_limit": None})
    assert _flat_entry_is_harness_valid({"type": "prompt", "prompt": "hi"})
    for bad in (
        {"command": "/bin/other", "timeout": None},
        {"command": "/bin/other", "matcher": None},
        {"command": "/bin/other", "failClosed": None},
        {"type": "prompt", "prompt": "hi", "model": None},
        {"command": "/bin/other", "timeout": "30s"},
        {"command": "/bin/other", "type": None},
    ):
        assert not _flat_entry_is_harness_valid(bad), bad
    assert _is_positive_int_value(1)
    assert _is_positive_int_value(1.0)
    assert not _is_positive_int_value(0)
    assert not _is_positive_int_value(True)
    assert not _is_positive_int_value("1")


def test_cursor_flat_validator_regex_and_loop_limit_semantics():
    """The matcher is judged only in the SAFE direction: a JS-only-valid
    matcher Python rejects must be ACCEPTED (a valid Cursor config must still
    install), a Python-only construct JS rejects must be REFUSED, a matcher
    BOTH engines reject must be REFUSED, an integral float ``loop_limit`` is
    valid, and a matcher Python cannot compile must not escape as a traceback.

    Mutation: drop the Python-only denylist — ``(?i)a`` is accepted and this
    REDs; refuse on any Python ``re.error`` — the JS-only matcher is refused
    and this REDs; accept without the JS-only marker check — ``(`` is accepted
    and this REDs; use ``isinstance(int)`` for loop_limit — ``2.0`` is refused
    and this REDs."""
    from tortoise.hook_install import _flat_entry_is_harness_valid as ok
    # JS-only but valid: named groups and a Unicode property escape
    assert ok({"command": "/x", "matcher": "(?<name>a)"})
    assert ok({"command": "/x", "matcher": "\\p{L}+"})
    # an escaped quantifier is valid in BOTH engines
    assert ok({"command": "/x", "matcher": "\\++"})
    # Python-only: JS `new RegExp` throws on each of these
    for bad in ("(?i)a", "(?>a)", "a*+", "(?P<n>a)", "(?-i:a)"):
        assert not ok({"command": "/x", "matcher": bad}), bad
    # a matcher BOTH engines reject, with no JS-only marker, is refused
    for bad in ("(", "[", "a**"):
        assert not ok({"command": "/x", "matcher": bad}), bad
    # Cursor's own wildcard sentinel is always valid
    assert ok({"command": "/x", "matcher": "*"})
    # an integral float loop_limit is valid (JS Number.isInteger(2.0))
    assert ok({"command": "/x", "loop_limit": 2.0})
    assert not ok({"command": "/x", "loop_limit": 0})
    # deeply nested groups must not escape as a traceback (they refuse)
    assert ok({"command": "/x", "matcher": "(" * 600 + ")" * 600}) is False


def test_cursor_upgrade_refuses_structure_even_when_version_is_bad(home):
    """A document with BOTH a bad version and a structural defect is a MANUAL
    fix: `upgrade` must REFUSE, not repair the version and leave a file Cursor
    still rejects.

    Mutation: report the version finding and skip the structural one (the
    pre-fix ordering) — `upgrade` sets version=1, appends its entry, returns
    ok, and this REDs."""
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "hooks.json").write_text(json.dumps(
        {"hooks": {capture_install.CURSOR_EVENT: [
            {"hooks": [{"type": "command", "command": "/x"}]}]}}))
    root = capture_install.cursor_home(home)

    kinds = {f.kind for f in hook_install.detect_install(root, "cursor")}
    assert "settings-unreadable-entry" in kinds, kinds
    assert "settings-invalid-version" in kinds, kinds
    result = hook_install.upgrade_install(root, "cursor")
    assert result.refused is not None, result.actions


def test_cursor_version_1_0_is_valid_and_not_rewritten(home):
    """JS ``Number.isInteger(1.0)`` is true, so a user's ``"version": 1.0``
    is valid; the installer must not report drift or rewrite it.

    Mutation: use ``isinstance(version, int)`` — 1.0 reads as invalid, is
    flagged/rewritten, and this REDs."""
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "hooks.json").write_text(json.dumps(
        {"version": 1.0, "hooks": {capture_install.CURSOR_EVENT: []}}))
    root = capture_install.cursor_home(home)

    findings = [f for f in hook_install.detect_install(root, "cursor")
                if f.kind == "settings-invalid-version"]
    assert findings == [], findings
    assert install_capture("cursor", home=home).ok
    assert _cursor_json(home)["version"] == 1.0


def test_cursor_root_is_home_scoped_and_ignores_an_unrelated_env(
        tmp_path, monkeypatch):
    """Cursor resolves ``~/.cursor/hooks.json`` and has NO config-dir env var —
    verified: the string ``CURSOR_HOME`` appears nowhere in Cursor 3.20.21's JS
    bundle, asar or binary (`CursorHooksService` joins
    ``pathService.userHome() / ".cursor"``).  The install must land in
    ``$HOME/.cursor`` regardless of any ambient ``CURSOR_HOME``, or it writes a
    file Cursor never reads — the silent no-capture class this seam exists to
    prevent.

    Mutation: declare ``root_env="CURSOR_HOME"`` on the cursor layout —
    setting it redirects the install and this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CURSOR_HOME", str(tmp_path / "elsewhere"))
    layout = hook_install.get_layout("cursor")

    assert layout.root_env is None, "Cursor has no config-dir env var"
    assert hook_install.default_root(layout, home) == home / ".cursor"
    assert install_capture("cursor", home=home).ok
    assert (home / ".cursor" / "hooks.json").is_file()
    assert not (tmp_path / "elsewhere").exists(), (
        "an ambient CURSOR_HOME redirected the install away from ~/.cursor")


def test_cursor_default_root_is_absolute_or_refuses(tmp_path, monkeypatch):
    """The resolver always returns an ABSOLUTE root — the layout's
    ``absolute_command`` invariant cannot hold otherwise.  A RELATIVE ``$HOME``
    (``Path.home()`` returns it verbatim) makes the root relative, so it must
    REFUSE loudly rather than register a command Cursor resolves somewhere
    unknowable.

    Mutation: return ``home / root_home_default`` without the absoluteness
    guard — a relative home yields a relative root and this REDs."""
    layout = hook_install.get_layout("cursor")
    assert hook_install.default_root(layout, tmp_path / "home").is_absolute()
    with pytest.raises(ValueError, match="absolute"):
        hook_install.default_root(layout, Path("relhome"))


def test_cursor_install_registers_an_absolute_command_and_status_clean(
        tmp_path, monkeypatch):
    """An install registers the script's ABSOLUTE path, and ``status``
    recognizes that registration in the same run.

    Mutation: register a relative command — the registered path is not
    absolute and ``status`` reports ``settings-stale-command`` → this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    resolved = home / ".cursor"

    assert install_capture("cursor", home=home).ok

    registered = _cursor_commands(home)
    assert registered == [
        str(resolved / "hooks" / capture_install.CURSOR_SCRIPT_NAME)], registered
    assert os.path.isabs(registered[0]), registered
    assert hook_install.detect_install(resolved, "cursor") == [], (
        "the installer produced state the drift detector calls drifted")


def test_cursor_reinstall_does_not_duplicate(tmp_path, monkeypatch):
    """Installing twice leaves ONE ``sessionEnd`` registration.

    Mutation: the detector does not recognize our own registration, so the
    second install appends a duplicate → this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    for _ in range(2):
        assert install_capture("cursor", home=home).ok

    assert len(_cursor_entries(home)) == 1, _cursor_json(home)


# The `--dir`-vs-unresolvable-HOME boundary is covered for cursor by
# `test_explicit_dir_keeps_an_unresolvable_home_irrelevant` (harness matrix
# includes "cursor"), not duplicated here.


def test_cursor_install_is_home_scoped_not_project_scoped(tmp_path):
    """Cursor reads hook registrations from the HOME-scoped ``.cursor/
    hooks.json`` (verified against Cursor 3.20.21's bundle); a project-local
    ``<repo>/.cursor/hooks.json`` is gated on workspace trust and fires
    nothing when untrusted. The installer must write HOME-scoped even when a
    project ``root`` is supplied.

    Mutation: write the registration into ``root/.cursor/hooks.json`` — the
    install reports success while Cursor never reads it, and this REDs."""
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    home.mkdir()
    proj.mkdir()

    res = install_capture("cursor", root=proj, home=home)

    assert res.ok, res.error
    assert (home / ".cursor" / "hooks.json").is_file()
    assert not (proj / ".cursor").exists(), (
        "the capture seam must not be written to the untrusted project path")


def test_cursor_install_is_a_clean_no_op_on_rerun(home):
    """Re-running is the upgrade path and must be a byte-level no-op.

    Mutation: append the registration unconditionally (a second run emits a
    duplicate ``sessionEnd`` entry)."""
    assert install_capture("cursor", home=home).ok
    json_path = home / ".cursor" / "hooks.json"
    script = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    before = (json_path.stat().st_mtime_ns, script.stat().st_mtime_ns)

    again = install_capture("cursor", home=home)

    assert again.ok and again.changed is False, again.actions
    assert (json_path.stat().st_mtime_ns, script.stat().st_mtime_ns) == before
    assert len(_cursor_commands(home)) == 1, _cursor_json(home)


def test_cursor_install_preserves_foreign_keys_events_and_hooks(home):
    """Merge, never overwrite: an unrelated top-level key, another event, a
    foreign hook in the SAME ``sessionEnd`` list, and the required ``version``
    key all survive.

    Mutation: write the document wholesale (the foreign hook is lost)."""
    doc = {
        "version": 1,
        "editor": "cursor",
        "hooks": {
            "beforeSubmitPrompt": [{"command": "/bin/other"}],
            "sessionEnd": [{"command": "/bin/other-end"}],
        },
    }
    path = home / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc))

    assert install_capture("cursor", home=home).ok

    merged = _cursor_json(home)
    assert merged["version"] == 1
    assert merged["editor"] == "cursor"
    assert merged["hooks"]["beforeSubmitPrompt"][0]["command"] == "/bin/other"
    assert "/bin/other-end" in _cursor_commands(home)
    assert len(_cursor_commands(home)) == 2, merged


def test_cursor_install_repairs_a_stale_relative_command_in_place(home):
    """A registration of ours whose command is relative/stale must be repaired
    to the absolute path, not left as a silent no-capture.

    Mutation: skip the repair loop in ``merge_cursor_capture_hooks`` — the
    stale command survives and this REDs."""
    script = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_bytes((_REPO_ROOT / "tortoise" / "cursor-hooks"
                        / "session-end.sh").read_bytes())
    (home / ".cursor" / "hooks.json").write_text(json.dumps({"version": 1,
        "hooks": {capture_install.CURSOR_EVENT: [{
            "command": f"hooks/{capture_install.CURSOR_SCRIPT_NAME}"}]}}))

    assert install_capture("cursor", home=home).ok

    assert _cursor_commands(home) == [str(script)], _cursor_json(home)


def test_cursor_install_refuses_a_foreign_script_and_keeps_it(home):
    """A foreign file at OUR script path is another product's — refuse whole,
    never clobber.

    Mutation: write through the foreign file (it is destroyed while the
    install reports success)."""
    script = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n# someone else's hook\nexit 0\n")

    res = install_capture("cursor", home=home)

    assert not res.ok and "does not look like a Tortoise artifact" in res.error
    assert "someone else's hook" in script.read_text()


def test_cursor_install_preserves_a_differing_ours_script_as_bak(home):
    """A DIFFERING copy that DOES look like ours (a stale/edited Tortoise
    hook) is preserved as ``.bak`` before the shipped bytes replace it —
    never destroyed silently.

    Mutation: skip the backup in ``_install_script`` — this REDs."""
    script = home / ".cursor" / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\n# tortoise-hook-version: 0\n"
                      "# a local Tortoise edit\nexit 0\n")

    assert install_capture("cursor", home=home).ok

    backup = script.with_suffix(script.suffix + ".bak")
    assert backup.is_file(), "the differing ours-like copy was not preserved"
    assert "a local Tortoise edit" in backup.read_text()
    assert script.read_bytes() == (
        _REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh").read_bytes()


def test_cursor_install_refuses_invalid_hooks_json(home):
    """An unparsable ``hooks.json`` must never be clobbered.

    Mutation: fall back to ``{}`` on a parse error — the user's file is
    destroyed and this REDs."""
    path = home / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")

    res = install_capture("cursor", home=home)

    assert not res.ok and "not valid JSON" in res.error
    assert path.read_text() == "{ not json"


def test_cursor_install_refuses_non_utf8_hooks_json(home):
    """A non-UTF-8 ``hooks.json`` must be refused, never silently rewritten
    (decoding with ``errors="replace"`` would corrupt the user's bytes on the
    merge write-back).

    Mutation: read with ``errors="replace"`` — the file is rewritten and this
    REDs."""
    path = home / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"hooks": {"sessionEnd": [\xff\xfe]}}')

    res = install_capture("cursor", home=home)

    assert not res.ok and "not valid UTF-8" in res.error
    assert path.read_bytes() == b'{"hooks": {"sessionEnd": [\xff\xfe]}}'


def test_cursor_install_refuses_a_symlinked_intermediate_dir(home):
    """A symlinked intermediate directory (``.cursor/hooks`` -> an in-root
    dir) cannot be replaced by a regular file and is not an install
    ``hooks status`` reads as current (`upgrade` refuses it) — so the install
    must refuse it too, not write through and print success.

    Mutation: accept the symlinked ``hooks/`` dir (the install writes through
    it and reports success while ``status`` reports ``symlinked-install``) —
    this REDs."""
    real = home / ".cursor" / "real-hooks"
    real.mkdir(parents=True)
    (home / ".cursor" / "hooks").symlink_to(real, target_is_directory=True)

    res = install_capture("cursor", home=home)

    assert not res.ok, res.actions
    assert "symbolic link" in res.error or "symlink" in res.error.lower()
    assert not (real / capture_install.CURSOR_SCRIPT_NAME).exists()


def test_cursor_dry_run_writes_nothing(tmp_path):
    """``--dry-run`` is write-free.

    Mutation: drop the ``dry_run`` gate on the script/settings writes — files
    appear on disk and this REDs."""
    home = tmp_path / "home"
    home.mkdir()

    res = install_capture("cursor", home=home, dry_run=True)

    assert res.ok, res.error
    assert res.changed is True
    assert not (home / ".cursor").exists()


def test_cursor_install_then_status_is_clean_and_upgrade_is_a_no_op(home):
    """The Cursor seam ships the SAME version-marker/settings contract as
    Claude/Codex, so it is covered by the layout registry — not an
    install-only fork: `detect_install` reads the produced state as current
    and `upgrade_install` changes nothing.

    Mutation: drop the cursor entry from `hook_install.HARNESS_LAYOUTS` —
    `get_layout("cursor")` raises `unknown harness 'cursor'`, so a stale
    installed hook is never flagged or repaired, and this REDs."""
    layout = hook_install.get_layout("cursor")
    # Readable, not a literal generation — same reasoning as the codex seam
    # above (#4544: cursor was bumped 1 -> 2 by #4314). The generations are
    # pinned deliberately by `test_shipped_install_contract_generations`.
    assert hook_install.contract_version(layout) is not None, (
        "the shipped cursor hook carries no readable install contract")

    res = install_capture("cursor", home=home)
    assert res.ok, res.error
    cursor_root = capture_install.cursor_home(home)

    assert hook_install.detect_install(cursor_root, "cursor") == [], (
        "the installer produced state the drift detector calls drifted")
    upgrade = hook_install.upgrade_install(cursor_root, "cursor")
    assert upgrade.refused is None, upgrade.refused
    assert upgrade.actions == [], (
        f"upgrade was not a no-op on a fresh install: {upgrade.actions}")

    again = install_capture("cursor", home=home)
    assert again.ok and again.changed is False, (
        "re-installing over a status-current install was not a clean no-op")


def test_cursor_hooks_status_reports_the_install_as_current(cli):
    """`tortoise hooks status --harness cursor` names the harness instead of
    rejecting it, and reads a fresh install as current.

    Mutation: remove the cursor layout — the CLI exits 1 with `unknown harness
    'cursor'` and this REDs."""
    run, _root, home = cli
    assert install_capture("cursor", home=home).ok

    r = run("hooks", "status", "--harness", "cursor",
            "--dir", str(capture_install.cursor_home(home)))

    assert r.returncode == 0, r.stderr
    assert "unknown harness" not in (r.stdout + r.stderr), r.stderr
    assert "are current" in r.stdout, r.stdout


def test_cursor_hooks_status_defaults_to_cursor_home_not_the_cwd(cli):
    """With NO ``--dir``, `tortoise hooks status --harness cursor` resolves its
    root from ``~/.cursor`` (``$HOME/.cursor``) — the only path Cursor reads
    — not the cwd.

    Mutation: resolve the default root from the cwd (``--dir .``) → the check
    lands on a path with no install, reports ``missing-script`` +
    ``missing-hook-entry``, and exits 1 → this REDs."""
    run, root, home = cli
    assert install_capture("cursor", home=home).ok
    cursor_root = capture_install.cursor_home(home)

    r = run("hooks", "status", "--harness", "cursor")  # no --dir

    assert r.returncode == 0, r.stdout + r.stderr
    assert "are current" in r.stdout, r.stdout
    assert str(cursor_root) in r.stdout, r.stdout
    # the untrusted project-local path Cursor never reads was not inspected
    assert not (root / "hooks.json").exists()


def test_cursor_hooks_upgrade_defaults_to_cursor_home_not_the_cwd(cli):
    """With NO ``--dir``, `tortoise hooks upgrade --harness cursor` writes into
    ``~/.cursor`` — the script plus an ABSOLUTE registration — and leaves the
    project path untouched.

    Mutation: resolve the default root from the cwd (``--dir .``) → the
    upgrade writes ``<cwd>/hooks.json`` and ``<cwd>/hooks/`` with a RELATIVE
    command, prints ``upgraded.``, and the real ``~/.cursor/hooks.json`` is
    never created → this REDs (the #3819 silent no-capture)."""
    run, root, home = cli
    cursor_root = capture_install.cursor_home(home)
    assert not cursor_root.exists()

    r = run("hooks", "upgrade", "--harness", "cursor")  # no --dir

    assert r.returncode == 0, r.stdout + r.stderr
    installed = cursor_root / "hooks" / capture_install.CURSOR_SCRIPT_NAME
    assert installed.is_file(), r.stdout + r.stderr
    assert _cursor_commands(home) == [str(installed)], _cursor_json(home)
    assert os.path.isabs(_cursor_commands(home)[0])
    # nothing landed in the project path the old default would have written
    assert not (root / "hooks.json").exists(), r.stdout
    assert not (root / "hooks").exists(), r.stdout


# The `--dir`-vs-unresolvable-HOME boundary is covered for cursor by
# `test_explicit_dir_keeps_an_unresolvable_home_irrelevant` (harness matrix
# includes "cursor"), not duplicated here.


# ── the CLI surface (`tortoise install <harness>`) ──────────────────────


def test_cli_install_codex_installs_capture_into_the_codex_home(tmp_path):
    """The CLI installs BOTH codex halves: the per-turn read hook in the
    project and the capture seam in ``$CODEX_HOME``.

    Mutation: leave codex out of the capture dispatch in
    ``_cmd_install_hooks`` — no ``SessionEnd`` registration, this REDs."""
    root = tmp_path / "proj"
    home = tmp_path / "home"
    codex_home = tmp_path / "codex"
    root.mkdir()
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "CODEX_HOME": str(codex_home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    r = _run(("install", "codex", "--dir", str(root)), env, root)

    assert r.returncode == 0, r.stderr
    assert (codex_home / "hooks" / capture_install.CODEX_SCRIPT_NAME).is_file()
    reg = json.loads((codex_home / "hooks.json").read_text())
    assert reg["hooks"][capture_install.CODEX_EVENT]
    # #15816: Codex hooks are unified in $CODEX_HOME/hooks.json (the real file
    # Codex reads) rather than dead project-local .codex/hooks.json.
    assert "UserPromptSubmit" in reg["hooks"]
    assert (codex_home / "hooks" / "volunteer-turn.sh").is_file()

    # P1-3: the trust guidance must name the ACTUAL effective capture file
    # ($CODEX_HOME/hooks.json), not the dead project-local one — following the
    # wrong hint leaves the HOME-scoped hook untrusted and captures nothing.
    assert str(codex_home / "hooks.json") in r.stdout, r.stdout
    assert "$CODEX_HOME/hooks.json" in r.stdout, r.stdout
    assert "TRUST" in r.stdout, r.stdout


def test_cli_install_cursor_installs_capture_and_discloses_the_cloud_agent_limit(
        tmp_path):
    """`tortoise install cursor` installs the HOME-scoped capture seam and
    DISCLOSES the cloud-agent limitation on the install surface (owner ruling,
    #3819) — never a buried footnote.

    #2122 / #11807: the limitation is disclosed as the LOAD PATH this install
    writes (user-level, unreadable from a cloud agent VM), NOT as the blanket
    "IDE-ONLY" absolute — Cursor fires both events on Self-Hosted Machines
    workers, so the absolute over-asserts its own source.

    Mutation: drop cursor from the capture dispatch in `_cmd_install_hooks` —
    no `sessionEnd` registration lands and this REDs."""
    root = tmp_path / "proj"
    home = tmp_path / "home"
    cursor_home = home / ".cursor"
    root.mkdir()
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    r = _run(("install", "cursor", "--dir", str(root)), env, root)

    assert r.returncode == 0, r.stdout + r.stderr
    assert (cursor_home / "hooks"
            / capture_install.CURSOR_SCRIPT_NAME).is_file()
    reg = json.loads((cursor_home / "hooks.json").read_text())
    entry = reg["hooks"][capture_install.CURSOR_EVENT][0]
    assert entry["command"].endswith(capture_install.CURSOR_SCRIPT_NAME)
    assert "hooks" not in entry, "the entry must be flat (#3819)"
    # cursor has no read seam — nothing may be written to a project cline path
    # (both the live `.clinerules/hooks` seam and the pre-#2124 `.cline/hooks`)
    assert not (root / ".clinerules").exists(), r.stdout
    assert not (root / ".cline").exists(), r.stdout
    # the platform-limit disclosure is on the install surface — stated as the
    # LOAD PATH (this install is user-level, and a cloud agent VM cannot read
    # it), never as a blanket "IDE-ONLY" absolute: Cursor's own page fires BOTH
    # events on Self-Hosted Machines workers, so the absolute is unsupported
    # (#11806 review P1, tracked as #11807).
    assert "USER-level file" in r.stdout, r.stdout
    assert "CLOUD" in r.stdout.upper(), r.stdout
    # ⛔ BOTH mentions of the scoping are pinned, not one (#11810 review r24 P2).
    # The message states the HOSTED scope twice — the load-path clause ("which a
    # hosted Cursor cloud agent VM cannot read") and the consequence clause
    # ("a session running in a hosted cloud agent VM is NOT captured") — and only
    # the second was pinned, so dropping `hosted` from the FIRST left the whole
    # suite GREEN. It is a CLAIM-SHAPED presence leg plus an absence leg on the
    # unscoped form; the absence needle is provably NOT a substring of the
    # scoped one (the qualifier sits between "a" and "Cursor"), so it cannot
    # RED correct text.
    # ⛔ AND ON A LOWERED COPY (#11810 review r26 P3): this absence leg was the
    # one guard in the block left case-EXACT after r25 lowered the six below it,
    # on the stated principle that the claim is the words and never their
    # casing — and the message's OWN `install --list` line already prints
    # `A HOSTED CURSOR CLOUD AGENT VM …` in caps, so a re-cased unscoped clause
    # ("which a CURSOR CLOUD AGENT VM cannot read") stayed GREEN. Verified: the
    # banned form is not a substring of the scoped one, so lowering cannot RED
    # correct text.
    lowered = r.stdout.lower()
    assert "which a hosted Cursor cloud agent VM cannot read" in r.stdout, r.stdout
    assert "which a cursor cloud agent vm cannot read" not in lowered, r.stdout
    assert "no editor-lifetime session boundary" in r.stdout, r.stdout
    # #2122: the disclosure must cover the INJECTION hook too, not only
    # capture. Cursor's docs exclude `sessionStart` from cloud agents and say a
    # user-level `~/.cursor/hooks.json` is not loaded there at all, so a message
    # naming only `sessionEnd` leaves the user believing the cold-context digest
    # still reaches a cloud session.
    assert "All four Cursor hooks (including preCompact compaction-survival) are registered in" in r.stdout, r.stdout
    assert "NOT injected" in r.stdout, r.stdout
    # the SENTENCE, not two words from elsewhere in the output: the old
    # conjunct-only assert stayed green with this clause deleted (review P2).
    assert "that 'sessionStart' is not available in cloud agents" in r.stdout, r.stdout
    assert "User-level hooks" in r.stdout, r.stdout
    # ⛔ THE PUNCTUATION IS THE CLAIM, so these two read RAW stdout (#11810 review r15 P3 #7,
    # carried here by #13439 — the doc↔message pin that used to hold it was a doc-text pin and
    # was retired, but this leg asserts the SHIPPED output, not any document). The pre-fix message
    # read `…in cloud agents', and that 'User-level hooks…` — the `'` after `agents` closed a
    # quotation that was never opened. Every needle above is a substring of BOTH forms
    # (`"that 'sessionStart' is not available in cloud agents"` ends before the comma), so a
    # revert to the broken apostrophe merged green until this arm existed. Verified by mutation:
    # re-insert the defect at `tortoise/__main__.py` (the `Cursor's docs say` sentence) and this
    # test REDs; nothing else in the suite does.
    assert "agents, and that 'User-level hooks" in r.stdout, r.stdout
    assert "agents', and that 'User-level hooks" not in r.stdout, r.stdout
    # …and the qualification that keeps the claim true: the third surface where
    # both events DO fire, with the page's own `and on Enterprise` gate kept — a
    # non-Enterprise self-hosted customer must not read that team/enterprise
    # hooks reach their workers (review round 3, P2) — none of which this
    # installer writes (#11807).
    assert "Self-Hosted Machines" in r.stdout, r.stdout
    assert "none of which this installer writes" in r.stdout, r.stdout
    assert ("plus team and enterprise-managed hooks on Enterprise"
            in r.stdout), r.stdout
    # ⛔ THE CLAIM, NOT JUST THE TERM. The absence guard below bans the shape
    # "hooks are IDE-ONLY"; it must NOT ban accurate prose that negates the
    # term ("these seams are not IDE-only"), which is the phrasing the matrix
    # row itself uses (review round 3, P2).
    # ⛔ CASE-INSENSITIVE (#11810 review r24 P3): the guard enumerated two casings,
    # so a third one — "Both Cursor hooks are IDE-Only." — passed GREEN. The
    # claim is the absolute, not its casing, so compare on a lowered copy; this
    # still leaves accurate NEGATED prose alone ("these seams are not IDE-only"
    # names `seams`, not `hooks`).
    assert "hooks are ide-only" not in r.stdout.lower(), r.stdout
    # ⛔ AND THE ROUND-1 UNIVERSAL MAY NOT COME BACK UNPINNED. Review round 3
    # measured it: re-appending "neither … reaches a cloud agent" left the whole
    # suite GREEN, because every other assert is a presence pin on prose that
    # coexists with the absolute. Pin the scoping on THIS surface, not only on
    # the `install --list` line. The guards are CLAIM-SHAPED — "<X> reaches a
    # cloud agent" / "gets a Tortoise hook" — and the two subject-less ones are
    # DELIBERATELY OVER-BROAD: they also ban a hypothetical ACCURATE sentence
    # such as "the MCP pull seam reaches a cloud agent" (the message recommends
    # that surface). That is friction on correct prose — one reword — and it is
    # kept on purpose, because the narrower guard (matching only this
    # installer's seam names) would let a re-worded universal through.
    # ⛔ BUT THE LIST IS ENUMERATED, SO IT IS NOT COMPLETE — this comment used to
    # imply breadth solved re-wording, and review r9 measured that it does not:
    # appending "A Cursor cloud agent runs no Tortoise hook at all." to the
    # message stayed GREEN. "runs no Tortoise hook" is now listed because it is
    # the wording the RECORD itself uses (platform-seams.md: "a hosted Cursor
    # cloud agent runs no Tortoise hook at all"), so it is the phrasing a lane
    # would actually reuse — NOT because the list became complete. Any other
    # unlisted re-wording is still a residual. #11812 owns the DOC-side
    # structural form (derive the quoted span from the record and assert it is a
    # substring of the real stdout), which is a DIFFERENT leg from the
    # message-side per-mention qualifier scan — that scan is a separate residual
    # this pin does not implement, deliberately not added here because a
    # structural leg that reds on accurate prose is the friction above.
    # ⛔ The residual is recorded, not silently trusted: #11807 carries it, and
    # review rounds 6/7 both declined to hold the merge for it. Measured at r8:
    # injecting "The MCP pull seam reaches a cloud agent." REDs, and re-appending
    # the round-1 universal REDs on BOTH this arm and "neither the capture".
    # (An earlier version of this comment claimed the guards were "not
    # verb+object" — false of the `seam reaches a cloud agent` assert below. It
    # named that assert by LINE NUMBER instead, which is why the pointer went
    # stale the moment this PR added comment lines above it; name the predicate,
    # not the line.)
    assert "hosted cloud agent VM is NOT captured" in r.stdout, r.stdout
    # ⛔ CASE-INSENSITIVE TOO (#11810 review r25 P1), and for the SAME reason as
    # the `hooks are ide-only` guard two asserts up: an ENUMERATION is only as
    # good as its casing, and this one was case-exact. Measured against the real
    # `install cursor` stdout at `d5b23c02a`: re-appending the round-1 universal
    # as "No cloud agent session is captured or injected." (a sentence-initial
    # capital) stayed GREEN through `"no cloud agent session"`, and the
    # product-name casing this CLI itself prints ("tortoise …") stayed GREEN
    # through `"gets a Tortoise hook"`. Lowering only the haystack does not fix
    # the second one — the NEEDLES carry the capital too — so both sides are
    # lowered (in one `lowered` binding, shared with the absence leg above). The
    # claim is the words, never their casing.
    assert "neither the capture seam" not in lowered, r.stdout
    assert "hook reaches a cloud agent" not in lowered, r.stdout
    assert "seam reaches a cloud agent" not in lowered, r.stdout
    assert "gets a tortoise hook" not in lowered, r.stdout
    assert "no cloud agent session" not in lowered, r.stdout
    # review r9 (P3): the record's own phrasing, and therefore the one a lane
    # would reuse. Measured GREEN before this line existed.
    assert "runs no tortoise hook" not in lowered, r.stdout
    # …and the SECOND surface that states this claim -- `install --list` -- was
    # pinned by nothing at all, so a revert there was silent.
    listing = _run(("install", "--list"), env, root)
    assert listing.returncode == 0, listing.stdout + listing.stderr
    cursor_lines = [ln for ln in listing.stdout.splitlines()
                    if "tortoise install cursor" in ln]
    assert len(cursor_lines) == 1, listing.stdout
    # ⛔ THE LISTING WAS THE ONE SURFACE LEFT UNSCOPED (r5). It said "A CURSOR
    # CLOUD AGENT VM gets neither hook" — and then, in the SAME sentence,
    # "Self-Hosted Machines workers DO fire both". A reader meets the universal
    # first and the contradiction second, so the universal is what they keep:
    # exactly the over-assertion this PR removes one surface over. The scope
    # the message, this PR's own matrix row, and the install surface all use is
    # HOSTED, so the listing must carry the same qualifier. Claim-shaped, so a
    # reflow that drops the word REDs instead of passing silently.
    assert ("A HOSTED CURSOR CLOUD AGENT VM gets none of these hooks"
            in cursor_lines[0]), cursor_lines[0]
    assert "postToolUse" in cursor_lines[0], cursor_lines[0]
    assert "preCompact" in cursor_lines[0], cursor_lines[0]
    assert "Self-Hosted Machines" in cursor_lines[0], cursor_lines[0]
    assert "on Enterprise" in cursor_lines[0], cursor_lines[0]
    assert "hooks are ide-only" not in listing.stdout.lower(), listing.stdout


# ⛔ THE DOC↔MESSAGE PIN THAT USED TO LIVE IN ITS OWN `tier1`-REGISTERED MODULE
# (`tests/test_11810_platform_seams_doc_pin.py`) was RETIRED by `#13439`: its
# behaviour arm is the install-message assertion ABOVE (both mentions of the
# HOSTED scoping, plus the absence legs on the unscoped form), which this file
# already carried. The record (`docs/research/2026-09-01-gbrain-learnings/
# platform-seams.md`) is the TARGET, not the subject: re-wording it must not red
# the suite, and dropping `hosted` from the shipped message must (see
# `CONTRIBUTING.md`, "A test asserts behaviour; a document states the target").
# ⚠️ The surviving arm runs on the `api` surface — a `tortoise/__main__.py` diff
# selects it — which is the diff that can break the message.


def test_cli_install_cursor_uninstall_says_the_seam_remains(tmp_path):
    """`tortoise install cursor --uninstall` must NOT route to the read-hook
    surface (which exits 1 with "has no shell-hook read seam") while the
    capture hook stays live — Cursor has no read seam, so the honest answer is
    a note naming what to delete (#3819).

    #2122: the note names EVERY script and event the Cursor layout installs —
    naming only `tortoise-session-end.sh` read as "capture uninstalled" while
    the `sessionStart` injection registration stayed live (the #3963
    accounting rule, applied to the second Cursor script).  The names are
    DERIVED from `_cursor_layout().scripts`, so a third script cannot be
    forgotten here.

    Mutation: drop the cursor uninstall branch — the command exits 1 with the
    read-hook refusal and this REDs; retype the note with only session-end —
    the `tortoise-session-start.sh` assertion REDs."""
    from tortoise import hook_install

    root = tmp_path / "proj"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    assert _run(("install", "cursor", "--dir", str(root)), env, root).returncode == 0

    r = _run(("install", "cursor", "--uninstall", "--dir", str(root)),
             env, root)

    assert r.returncode == 0, r.stdout + r.stderr
    assert "left in place" in r.stdout, r.stdout
    for spec in hook_install.get_layout("cursor").scripts:
        assert spec.name in r.stdout, (spec.name, r.stdout)
        assert spec.event in r.stdout, (spec.event, r.stdout)
    # it never inspected/rewrote a cline registration as if it were cursor's
    assert not (root / ".clinerules").exists(), r.stdout
    assert not (root / ".cline").exists(), r.stdout


def test_cli_install_codex_second_run_is_a_no_op(cli):
    """A second run reports the no-op instead of re-installing.

    Mutation: reopen the settings write unconditionally — the CLI prints the
    install line again and this REDs."""
    run, root, _home = cli
    run("install", "codex", "--dir", str(root))

    r = run("install", "codex", "--dir", str(root))

    assert r.returncode == 0, r.stderr
    assert "already installed" in r.stdout, r.stdout


def test_cli_install_claude_installs_capture_in_a_temp_home(cli):
    """Mutation: drop the `_install_capture_seam` call from `_cmd_install_hooks`
    — exit 0, the read hook installed, and NO capture scripts on disk."""
    run, root, _home = cli

    r = run("install", "claude", "--dir", str(root))

    assert r.returncode == 0, r.stderr
    assert (root / ".claude" / "hooks" / "session-start.sh").is_file()
    assert (root / ".claude" / "hooks" / "session-end.sh").is_file()
    cfg = _settings(root)
    assert cfg["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == CLAUDE_TIMEOUT
    assert cfg["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"] == CLAUDE_TIMEOUT
    assert "UserPromptSubmit" in cfg["hooks"]  # the read hook still lands


def test_cli_install_claude_second_run_is_reported_as_a_no_op(cli):
    """The same command is the upgrade path. Mutation: append unconditionally
    in `merge_capture_hooks` (the second run duplicates the entries)."""
    run, root, _home = cli
    run("install", "claude", "--dir", str(root))
    before = _mtimes(root)

    r = run("install", "claude", "--dir", str(root))

    assert r.returncode == 0, r.stderr
    assert "capture seam already installed" in r.stdout
    cfg = _settings(root)
    assert len(cfg["hooks"]["SessionStart"]) == 1
    assert len(cfg["hooks"]["SessionEnd"]) == 1
    # the whole command is the upgrade path: a second run must not churn the
    # hooks OR settings.json (the read-hook half used to rewrite it every run)
    assert _mtimes(root) == before, "a re-run rewrote a file it should have skipped"


def test_cli_install_pi_writes_the_extension_into_the_temp_home(cli):
    """Mutation: add "pi" to the parser choices without handling it — the
    request falls into the cline branch and writes a bogus
    `.clinerules/hooks/UserPromptSubmit` instead of the capture extension."""
    run, root, home = cli

    r = run("install", "pi")

    assert r.returncode == 0, r.stderr
    assert (home / ".pi" / "agent" / "extensions"
            / capture_install.PI_EXTENSION_NAME).read_bytes() == _PI
    assert not (root / ".clinerules").exists(), "pi was mis-routed to the cline seam"
    assert not (root / ".cline").exists(), "pi was mis-routed to the cline seam"


def test_cli_install_pi_fails_loudly_and_preserves_the_blocking_file(cli):
    """Mutation: print success on a failed install (non-zero exit + a message
    on stderr are the whole contract)."""
    run, _root, home = cli
    (home / ".pi" / "agent").mkdir(parents=True)
    blocker = home / ".pi" / "agent" / "extensions"
    blocker.write_text("")

    r = run("install", "pi")

    assert r.returncode != 0, "a failed install exited 0"
    assert "Capture install FAILED" in r.stderr
    assert blocker.read_text() == ""


def test_cli_install_pi_dry_run_does_not_claim_installed(cli):
    """`--dry-run` writes nothing, so it must not print "installed".

    Mutation: print the pi success sentence unconditionally (a false success
    message over an install that deliberately did not happen)."""
    run, _root, home = cli

    r = run("install", "pi", "--dry-run")

    assert r.returncode == 0, r.stderr
    assert "Pi capture extension installed" not in r.stdout
    assert "[dry-run]" in r.stdout
    assert not (home / ".pi" / "agent" / "extensions"
                / capture_install.PI_EXTENSION_NAME).exists(), (
        "a dry run wrote the extension")


def test_cli_install_pi_dry_run_refuses_an_impossible_extensions_dir(cli):
    """`--dry-run` over an impossible install must refuse with a non-zero
    exit exactly as the real run does (#3808 R25).

    The write-free pre-flight probe (`_preflight_probe`) is what makes the two
    agree; only the `mkdir` is skipped when dry.  A file at
    ``~/.pi/agent/extensions`` is un-installable, so the dry run must not
    print ``[dry-run] would install …`` and exit 0 while the real run exits 1.

    Mutation: gate the pi probe behind ``if not dry_run`` — the dry run exits
    0 with the would-install line and this REDs on returncode."""
    run, _root, home = cli
    (home / ".pi" / "agent").mkdir(parents=True)
    blocker = home / ".pi" / "agent" / "extensions"
    blocker.write_text("")

    r = run("install", "pi", "--dry-run")

    assert r.returncode != 0, (r.returncode, r.stdout, r.stderr)
    assert "Capture install FAILED" in r.stderr, r.stderr
    assert "would install" not in r.stdout, r.stdout
    assert blocker.read_text() == "", "the dry run touched the blocker"


def test_cli_install_claude_dry_run_writes_nothing(cli):
    """`install claude --dry-run` must report what WOULD happen and write
    nothing — neither the hook scripts nor the merged ``settings.json``.

    Mutation: make ``_install_claude`` ignore ``dry_run`` (it writes the two
    scripts and the settings merge before printing) — the on-disk assertions
    below turn RED."""
    run, root, _home = cli

    r = run("install", "claude", "--dir", str(root), "--dry-run")

    assert r.returncode == 0, r.stderr
    # Nothing was written — not even the hooks directory. This is the primary
    # signal: a dry run that touched disk is the false-success shape.
    assert not (root / ".claude").exists(), "a dry run created .claude/"
    assert not (root / ".claude" / "hooks" / "session-start.sh").exists()
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists()
    assert not (root / ".claude" / "settings.json").exists()
    # ...and it must still SAY what it would do, in dry-run voice.
    assert "[dry-run]" in r.stdout
    assert "would install" in r.stdout, r.stdout
    assert "would merge SessionStart + SessionEnd capture hooks" in r.stdout, (
        r.stdout)


def test_cli_install_claude_dry_run_refuses_an_impossible_hooks_dir(cli):
    """`--dry-run` over an impossible install must refuse with a non-zero exit
    exactly as the real run does — never print ``[dry-run] would install …``
    and exit 0 while the real run refuses (#3808 R25).

    ``_preflight_probe`` is the write-free half of the pre-flight (the `mkdir`
    is the other half and stays behind ``not dry_run``); running it on both
    paths is what makes the halves agree.  The read half's own probe
    (``_read_hook_refusal``) has always run its real checks, so a dry run that
    skipped the capture check contradicted it.

    Mutation: gate the claude probe behind ``if not dry_run`` — the dry run
    exits 0 with the would-install line and this REDs on returncode."""
    run, root, _home = cli
    hooks = root / ".claude" / "hooks"
    hooks.parent.mkdir(parents=True)
    hooks.write_text("not a directory\n")

    dry = run("install", "claude", "--dir", str(root), "--dry-run")

    assert dry.returncode != 0, (dry.returncode, dry.stdout, dry.stderr)
    assert "Capture install FAILED" in dry.stderr, dry.stderr
    assert "would install" not in dry.stdout, dry.stdout

    # ...and the REAL run refuses for the same reason: the halves agree.
    real = run("install", "claude", "--dir", str(root))
    assert real.returncode != 0, (real.returncode, real.stdout, real.stderr)

    assert hooks.read_text() == "not a directory\n"
    assert not (root / ".claude" / "settings.json").exists()


def test_cli_install_claude_read_half_refusal_writes_nothing(cli):
    """A malformed read-half registration (``UserPromptSubmit: {}``) must fail
    the WHOLE install with NOTHING written — not leave the capture scripts and
    their SessionStart/SessionEnd entries on disk while exiting 1.

    Mutation: drop the ``_read_hook_refusal`` preflight in
    ``_cmd_install_hooks`` — capture runs first, so the command exits 1 with
    the capture seam already installed and this REDs on the not-exists
    assertions."""
    run, root, _home = cli
    settings = root / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": {}}}))

    r = run("install", "claude")

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "UserPromptSubmit" in r.stderr, r.stderr
    # Nothing of EITHER half landed...
    assert not (root / ".claude" / "hooks").exists(), (
        "the capture scripts were written before the read half refused")
    # ...and the malformed file is exactly as the user left it.
    assert json.loads(settings.read_text()) == {
        "hooks": {"UserPromptSubmit": {}}}


def test_cli_install_codex_directory_hooks_json_is_a_populated_error(cli):
    """A directory at ``<root>/.codex/hooks.json`` must be a populated error,
    never an uncaught ``IsADirectoryError`` traceback.

    Mutation: drop the ``(OSError, RuntimeError)`` boundary in
    ``_install_read_hook`` — the CLI prints a traceback with
    ``IsADirectoryError`` and no ``Install failed`` line."""
    run, _root, _home = cli
    # #15816: Codex installs into $CODEX_HOME/hooks.json (default ~/.codex).
    (_home / ".codex" / "hooks.json").mkdir(parents=True)

    r = run("install", "codex")

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "Install failed" in r.stderr, r.stderr
    assert "not a regular file" in r.stderr or "IsADirectoryError" in r.stderr, r.stderr


def test_cli_install_codex_non_directory_root_writes_nothing(cli, tmp_path):
    """A ``--dir`` root that is not a real directory (a regular file, a
    symlink to a file, or a dangling symlink) must fail the read half and
    leave NOTHING on disk — never install the HOME-scoped codex capture seam
    and then exit 1 (#7807).

    The write-free pre-flight (``_read_hook_refusal``) deliberately performs
    no ``mkdir``, so a root SHAPE it never exercised slipped past it; the real
    read half then raised at ``<root>/.codex`` (``NotADirectoryError`` /
    ``FileExistsError``) — AFTER the capture half had already written
    ``$CODEX_HOME/hooks.json`` and ``tortoise-session-end.sh``.

    Mutation: drop the root-shape refusal in ``_install_read_hook_impl`` —
    the dry run passes, the capture seam lands, and the ``not exists``
    assertions RED."""
    run, _root, home = cli

    def _as_file(root):
        root.write_text("not a directory")

    def _as_symlink_to_file(root):
        (root.parent / "target-file").write_text("not a directory")
        root.symlink_to(root.parent / "target-file")

    def _as_dangling_symlink(root):
        root.symlink_to(root.parent / "does-not-exist")

    for name, shape in (("file", _as_file),
                        ("symlink-to-file", _as_symlink_to_file),
                        ("dangling-symlink", _as_dangling_symlink)):
        root = tmp_path / f"badroot-{name}"
        shape(root)

        r = run("install", "codex", "--dir", str(root))

        assert r.returncode == 1, (name, r.returncode, r.stdout, r.stderr)
        assert "Traceback" not in r.stderr, (name, r.stderr)
        # The refusal is read-only: nothing landed beneath the bad root...
        assert not (root / ".codex").exists(), name
        # ...and the HOME-scoped capture half never wrote a byte — this is the
        # atomicity property (#7807), so it is asserted before the message.
        assert not (home / ".codex" / "hooks.json").exists(), (
            f"{name}: the capture registration was written before the read "
            "half refused")
        assert not (home / ".codex" / "hooks"
                    / "tortoise-session-end.sh").exists(), (
            f"{name}: the capture script was written before the read half "
            "refused")
        assert "not a directory" in r.stderr, (name, r.stderr)


def test_cli_install_codex_non_directory_root_uninstall_is_a_clean_noop(cli, tmp_path):
    """``--uninstall`` against a non-directory root stays the clean no-op that
    #2383 promises, even though the SAME root shape is refused on the write
    path.

    A root that cannot host a registration is by definition one with no
    registration to remove, and an uninstall writes nothing — so the
    root-shape guard (#7807) protects a WRITE and therefore applies only where
    one happens. Without the ``not uninstall`` condition the guard turns a
    nothing-to-do uninstall into a new refusal, which is a behaviour change
    against #2383 (mutation: drop that condition — this test REDs at
    ``returncode == 1``).
    """
    run, _root, _home = cli
    root = tmp_path / "badroot-uninstall"
    root.write_text("not a directory")

    r = run("install", "codex", "--dir", str(root), "--uninstall")

    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "Refusing" not in r.stderr, r.stderr


def test_cli_install_codex_symlink_loop_is_a_populated_error(cli):
    """A ``.codex`` symlink loop must be a populated error, never an uncaught
    ``RuntimeError`` traceback (``Path.resolve()`` raises on a cycle).

    The refusal is the ESCAPE GUARD's, not the read half's boundary: since
    #11588 review cycle 10 the guard refuses a path whose destination cannot
    be established (it is not PROVEN to be inside the root), so the guard's
    ``Refusing:`` line is what the user sees and the ``RuntimeError`` never
    reaches the boundary. That is strictly better — the same rc 1, no
    traceback, plus the remedy — and it fires in the write-free dry run too.

    The assertion is the OBSERVABLE contract and the LABEL of the component
    that owns it (one refusal vocabulary per guard), not the exception class
    name: pinning ``RuntimeError`` here would RED the day the guard speaks,
    which is exactly what happened (#4001 R32).

    Mutation: drop the ``try/except (RuntimeError, OSError)`` around
    ``cp.resolve()`` in ``_escape_refusal`` — the exception escapes to the
    boundary and renders as ``Install failed: RuntimeError: Symlink loop``, so
    ``Refusing`` is absent and this REDs."""
    run, _root, _home = cli
    # #15816: Codex reads $CODEX_HOME (default ~/.codex), so place the loop there.
    (_home / ".codex").symlink_to(".codex")  # self-loop

    r = run("install", "codex")

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "Refusing" in r.stderr, r.stderr
    assert "symlink that cannot be resolved" in r.stderr, r.stderr


def test_cli_install_codex_non_ascii_registration_under_ascii_locale(tmp_path):
    """A UTF-8 registration file with one non-ASCII byte must not crash the
    install on a host whose ``locale.getencoding()`` is ASCII (#3808 R24).

    The byte-identical no-op guard re-read the target with NO explicit
    encoding, so the locale default applied and the UTF-8 bytes raised
    ``UnicodeDecodeError`` — a ``ValueError``, which the read half's
    ``(OSError, RuntimeError)`` boundary does not catch — so the CLI died
    with a traceback and exit 1.

    Mutation: drop ``encoding="utf-8"`` from that read (the default encoding
    decodes the file as ASCII and the run ends in ``Traceback``)."""
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    # #15816: Codex installs into $CODEX_HOME/hooks.json (default ~/.codex).
    target = home / ".codex" / "hooks.json"
    target.write_bytes('{"hooks": {},"note": "caf\u00e9"}'.encode("utf-8"))
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        # The canonical ASCII-locale recipe: coercion OFF, UTF-8 mode OFF.
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }
    # The bug EXISTS only where the default text encoding is ASCII, so prove
    # the child really is in that state — a superset codec (latin-1) would
    # decode the bytes and false-PASS this test without exercising R24.
    enc = subprocess.run(
        [sys.executable, "-c", "import locale; print(locale.getencoding())"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert enc.stdout.strip().lower() in ("ascii", "us-ascii",
                                          "ansi_x3.4-1968"), (
        f"child locale encoding is {enc.stdout.strip()!r}, not ASCII — this "
        "test cannot exercise the R24 decode")

    r = _run(("install", "codex", "--dir", str(root)), env, root)

    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    # The merge really happened (the non-ASCII sibling key survives escaped).
    merged = json.loads(target.read_text(encoding="utf-8"))
    assert merged["note"] == "caf\u00e9"
    assert any(
        "volunteer-turn.sh" in e.get("hooks", [{}])[0].get("command", "")
        for e in merged["hooks"]["UserPromptSubmit"]
        if isinstance(e, dict) and e.get("hooks")
    )


def test_cli_install_pi_uninstall_never_touches_a_cline_file(cli):
    """`pi --uninstall` takes the PI branch — it must never fall through to the
    cline target and rewrite `<dir>/.clinerules/hooks/UserPromptSubmit`.

    Mutation: route every `--uninstall` to `_install_read_hook` before the pi
    check (pi lands in that function's cline `else` branch, reads the cline
    file as if it were a pi registration, and prints a misleading path).

    #2119: pi NOW has a read seam — the second extension file `install pi`
    writes — so the branch no longer prints the "pi has no shell-hook read
    seam" no-op sentence this test used to pin; it removes
    `~/.pi/agent/extensions/tortoise-volunteer.ts` or says it is absent. The
    invariant under test is unchanged (the PI branch, not the cline one), so
    the stdout assertion pins THAT: the pi artifact is named, the cline
    target is not.

    The cline target is `.clinerules/hooks/UserPromptSubmit` — the path every
    Cline surface reads since #2124/#11588. The pre-#2124 `.cline/hooks` path
    this test used to name is the legacy one, so pinning the legacy path left
    the assertion looking at a file the cline branch no longer writes.
    """
    run, root, _home = cli
    cline = root / ".clinerules" / "hooks" / "UserPromptSubmit"
    cline.parent.mkdir(parents=True)
    original = json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "someone-elses.sh"}]}]}})
    cline.write_text(original)

    r = run("install", "pi", "--uninstall")

    assert r.returncode == 0, r.stderr
    assert capture_install.PI_VOLUNTEER_EXTENSION_NAME in r.stdout, r.stdout
    assert ".clinerules" not in r.stdout, r.stdout
    assert cline.read_text() == original, "the cline hook file was modified"


def test_cli_install_pi_uninstall_refuses_a_lookalike_it_did_not_write(cli):
    """`pi --uninstall` DELETES a file, so it must require PROOF of authorship.

    Review finding 2 (P2). The ownership gate used to be
    `hook_install._looks_like_our_script`, whose own docstring says it is
    FAIL-OPEN toward "ours" and "not a security boundary" — the bare
    identifier `TORTOISE_API_KEY` matches it. The two verbs do not carry the
    same cost when it is wrong: `install pi` on such a file keeps a `.bak`
    (measured: `backed up … → ….bak`, recoverable), while `--uninstall` deleted
    it outright, rc 0, no backup (measured, irrecoverable). So the destructive
    verb now requires byte-identity with the shipped source or the canonical
    version marker — neither of which a hand-written lookalike has.

    Mutation: revert the gate to `_looks_like_our_script` — the lookalike is
    deleted and this REDs on the return code and the survival assert.
    """
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)
    ext.parent.mkdir(parents=True)
    mine = (
        "// My own Pi extension, not Tortoise's.\n"
        "import { helper } from './mine.ts';\n"
        "const key = process.env.TORTOISE_API_KEY;\n"
        "export default { name: 'mine', key, helper };\n"
    )
    ext.write_text(mine, encoding="utf-8")

    r = run("install", "pi", "--uninstall")

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr, r.stderr
    assert ext.exists(), "a file this installer cannot prove it wrote is never deleted"
    assert ext.read_text(encoding="utf-8") == mine, "the bytes are untouched"


def test_cli_install_pi_uninstall_removes_an_older_generation_it_did_write(cli):
    """The proof must not be OVER-broad: an artefact of OURS that is merely a
    different generation (the canonical marker, not the shipped bytes) is
    still removable — otherwise the fix for finding 2 strands every install
    that predates the current source.

    Mutation: require byte-identity ALONE — a marked older generation is kept
    and this REDs on the removal assert.
    """
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)
    ext.parent.mkdir(parents=True)
    # The marker every generation of this artefact carries; the BODY is not the
    # current shipped one, so this is the stale-generation shape.
    ext.write_text(
        "// tortoise-hook-version: 17\n// an older read seam\n",
        encoding="utf-8",
    )

    r = run("install", "pi", "--uninstall")

    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not ext.exists(), "a marked artefact of ours is removable"


def test_cli_install_pi_uninstall_proves_ownership_without_the_shipped_source(
        cli, monkeypatch):
    """The SHIPPED SOURCE being unavailable is a fact about the PACKAGE, not
    about the target — and it must not turn a marked artefact of ours into
    an unprovable one (#11584 review finding 3).

    The bug: one `try` wrapped BOTH byte comparisons, so the `OSError` from
    `Path(source).read_bytes()` in a partially-extracted wheel (or after a
    downgrade) returned False before the marker fallback below it was ever
    consulted. `--uninstall` then printed "is not a Tortoise artifact this
    installer wrote" — a false accusation — about the user's own seam and
    refused the delete.

    Mutation: put both reads back in one `try` — this REDs on the verdict.
    """
    from dataclasses import replace

    _run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)
    ext.parent.mkdir(parents=True)
    ext.write_text(
        "// tortoise-hook-version: 17\n// an older read seam\n",
        encoding="utf-8",
    )

    contracts = dict(hook_install.ARTIFACT_CONTRACTS)
    contracts["pi"] = replace(contracts["pi"],
                              volunteer_source=home / "no-such-source.ts")
    monkeypatch.setattr(hook_install, "ARTIFACT_CONTRACTS", contracts)

    from tortoise.__main__ import _pi_volunteer_is_provably_ours

    assert _pi_volunteer_is_provably_ours(ext) is True, (
        "the canonical marker is proof on its own — an unavailable shipped "
        "source must fall through to it, not short-circuit to 'not ours'")


def test_cli_install_pi_names_only_the_half_it_actually_installed(cli):
    """The summary sentence must name a half that was WRITTEN, not the union
    (#11584 review finding 1).

    `capture_install._install_pi` writes TWO artifacts (capture + read seam)
    and unions their change into `InstallResult.changed`, so the old
    `claim = "Pi capture extension installed. " if result.changed` printed the
    capture sentence for a run that wrote ONLY the read seam — the #3808 R13
    over-claim the function's own docstring forbids. Reproduced on both
    shapes below.

    Mutation: gate `claim` on `result.changed` again — both assertions RED.
    """
    run, _root, home = cli
    ext_dir = home / ".pi" / "agent" / "extensions"
    read_seam = ext_dir / capture_install.PI_VOLUNTEER_EXTENSION_NAME

    first = run("install", "pi")
    assert first.returncode == 0, first.stderr
    assert "Pi capture extension installed" in first.stdout, first.stdout

    # (a) capture byte-identical; ONLY the read seam is stale.
    read_seam.write_text("// tortoise-hook-version: 17\n// stale read seam\n",
                         encoding="utf-8")
    stale = run("install", "pi")
    assert stale.returncode == 0, stale.stderr
    assert "per-turn read seam" in stale.stdout, stale.stdout
    assert "Pi capture extension installed" not in stale.stdout, (
        "the capture half was byte-identical, so naming it is a claim about a "
        "file this run never touched:\n" + stale.stdout)

    # (b) the same after a read-seam uninstall: the capture half is untouched
    #     and only the read seam is written back.
    gone = run("install", "pi", "--uninstall")
    assert gone.returncode == 0, gone.stderr
    assert not read_seam.exists(), gone.stdout
    again = run("install", "pi")
    assert again.returncode == 0, again.stderr
    assert "per-turn read seam" in again.stdout, again.stdout
    assert "Pi capture extension installed" not in again.stdout, again.stdout


def test_cli_install_pi_disabling_a_legacy_extension_is_not_a_capture_install(cli):
    """Disabling a legacy extension MUTATES behaviour but writes neither
    artifact — so it must not be reported as installing the capture one
    (#11584 review round 8).

    The round-7 fix keyed the capture flag off `changed`, which unions THREE
    things: the legacy disable, the capture write, and the read-seam write.
    On this shape the capture file is byte-identical and never written, yet
    `changed` is True from the legacy rename — so the old gate printed "Pi
    capture extension installed.", the same #3808 R13 over-claim one level
    down. The action line below still reports the disable truthfully.

    Mutation: set the capture flag from `changed` again (rather than at the
    write) — this REDs.
    """
    run, _root, home = cli
    ext_dir = home / ".pi" / "agent" / "extensions"
    capture = ext_dir / capture_install.PI_EXTENSION_NAME

    first = run("install", "pi")
    assert first.returncode == 0, first.stderr
    before = capture.stat().st_mtime_ns

    # A legacy agent-infra extension at the directory form Pi also loads
    # (#3713): the installer renames it aside and writes neither artifact.
    (ext_dir / "tortoise-capture").mkdir(parents=True)
    second = run("install", "pi")

    assert second.returncode == 0, second.stderr
    assert "disabled legacy capture extension" in second.stdout, second.stdout
    assert capture.stat().st_mtime_ns == before, "the capture file was rewritten"
    assert "Pi capture extension installed" not in second.stdout, (
        "the capture artifact was byte-identical and untouched; only a legacy "
        "extension was disabled:\n" + second.stdout)


def test_a_failed_read_seam_still_reports_the_capture_half_it_wrote(
        cli, monkeypatch):
    """`changed_artifacts` must be true on the ERROR returns too (#11584
    review round 8).

    Its docstring tells callers to ask it which artifacts a run changed rather
    than the union `changed`; left empty on an error return, a caller that
    follows that instruction reports "nothing was installed" for exactly the
    runs where a user most needs to be told what landed — here the capture
    half, written before the read seam failed.

    Mutation: omit `changed_artifacts` from the read-seam error return — REDs.
    """
    _run_cli, root, home = cli

    def boom(ext_dir, home_, dry_run=False):
        return False, [], "the read seam could not be written (injected)"

    monkeypatch.setattr(capture_install, "_install_pi_volunteer_artifact", boom)

    result = capture_install.install_capture("pi", root=root, home=home)

    assert not result.ok, result
    assert result.changed is True, "the capture half was written"
    assert result.changed_artifacts == (capture_install.PI_EXTENSION_NAME,), (
        "the error return must still name the artifact that DID land, or the "
        "field's own contract is false on exactly the failure paths")


def test_a_dry_run_reports_no_artifact_as_written(cli):
    """`changed` keeps its would-change meaning under `--dry-run`, but
    `changed_artifacts` answers "what did this run WRITE" — nothing
    (#11584 review round 9).

    The round-8 fix set the flags at the write sites, but `capture_written` was
    still set OUTSIDE the non-dry-run arm and `read_seam_written` was plain
    `v_changed`, so a virgin `HOME` reported BOTH artifacts as written while
    the extensions directory did not exist on disk. The field's docstring, the
    `_written()` docstring and that commit's own comment all said otherwise, and
    a caller keying its "installed" sentence on the field would claim an
    install over a documented no-write run — the #3808 R13 class again.

    Mutation: set `capture_written` outside the `else:` arm (or drop the
    `and not dry_run` from the read seam) — this REDs.
    """
    _run_cli, root, home = cli

    result = capture_install.install_capture("pi", root=root, home=home,
                                             dry_run=True)

    assert result.ok, result
    assert result.changed is True, (
        "a dry run still reports what it WOULD change")
    assert result.changed_artifacts == (), (
        "a dry run writes nothing, so no artifact may be named as written")
    assert not (home / ".pi" / "agent" / "extensions").exists(), (
        "the dry run created the extensions directory")


def test_cli_install_pi_uninstall_preserves_a_locally_edited_seam(cli):
    """A locally-edited read seam is provably OURS and provably NOT what we
    shipped — so the deleting verb must preserve it (#11584 review round 9).

    `_pi_volunteer_is_provably_ours` proves authorship (bytes OR the canonical
    marker), and a user edit keeps the marker, so `--uninstall` deleted the
    edit with no copy while the sibling verb on the same file (`install pi`)
    backed it up. That is the unrecoverable-delete hazard this verb's own
    docstring names, applied to our own edited artifact.

    Mutation: drop the `_pi_volunteer_local_edit_backup` call — the `.bak`
    assert REDs and the edit is lost.
    """
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)

    assert run("install", "pi").returncode == 0
    edited = ext.read_text(encoding="utf-8") + "// my local tweak\n"
    ext.write_text(edited, encoding="utf-8")

    r = run("install", "pi", "--uninstall")

    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not ext.exists(), "the seam itself is removed"
    backup = ext.with_suffix(ext.suffix + ".bak")
    assert backup.is_file(), (
        "a locally edited seam must be preserved before it is deleted:\n"
        + r.stdout)
    assert backup.read_text(encoding="utf-8") == edited, (
        "the backup must hold the EDITED bytes, not the shipped ones")


def test_cli_install_pi_uninstall_refuses_to_delete_when_the_edit_cannot_be_preserved(
        cli):
    """The backup is what makes this delete recoverable, so a backup that cannot
    be WRITTEN must abort the delete with a message (#11584 review round 10).

    The round-9 fix put the backup call in `_uninstall_pi_volunteer` OUTSIDE any
    `try`, while every sibling failure path in the same verb catches `OSError`
    and prints a sentence. On an unwritable extensions directory (a read-only
    mount, a root-owned dir) the user got a raw `PermissionError` traceback out
    of `python -m tortoise`, on the verb whose own docstring says a delete has
    no undo — and no message saying the edit could not be preserved.

    The polarity matters as much as the message: this must FAIL CLOSED. A
    helper that reported "nothing to preserve" would send the caller on to
    `unlink()`, destroying exactly the edit the backup exists for.

    Mutation: drop the `except OSError` guard around the backup call — the
    stderr assertion REDs with a traceback (verified), and the seam survives
    only because the raise happens to precede the unlink.
    """
    if os.geteuid() == 0:  # pragma: no cover - CI runs unprivileged
        pytest.skip("root ignores directory permissions, so the backup lands")
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)

    assert run("install", "pi").returncode == 0
    edited = ext.read_text(encoding="utf-8") + "// my local tweak\n"
    ext.write_text(edited, encoding="utf-8")
    os.chmod(ext.parent, 0o500)
    try:
        r = run("install", "pi", "--uninstall")
    finally:
        os.chmod(ext.parent, 0o755)

    assert r.returncode != 0, (
        "an un-preservable local edit must not report success:\n" + r.stdout)
    assert "Traceback" not in r.stderr, (
        "a documented refusal, not a crash:\n" + r.stderr)
    assert "Cannot preserve" in r.stderr, (
        "the refusal must say the backup could not be written:\n" + r.stderr)
    assert str(ext) in r.stderr, (
        "the refusal must name the seam:\n" + r.stderr)
    assert "Nothing was removed" in r.stderr, (
        "the user must be told the delete did not happen:\n" + r.stderr)
    assert ext.is_file(), "the edited seam was deleted without a backup"
    assert ext.read_text(encoding="utf-8") == edited, "the edit is gone"
    assert not ext.with_suffix(ext.suffix + ".bak").exists(), (
        "no partial backup may be left behind")


def test_cli_install_pi_uninstall_writes_no_backup_for_an_unedited_seam(cli):
    """The backup is for LOCAL EDITS only: the ordinary uninstall must not
    litter the extensions directory with a `.bak` of a file it can rewrite.
    """
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_VOLUNTEER_EXTENSION_NAME)

    assert run("install", "pi").returncode == 0
    r = run("install", "pi", "--uninstall")

    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not ext.exists()
    assert not ext.with_suffix(ext.suffix + ".bak").exists(), (
        "an unedited seam is a copy this installer can rewrite — no .bak")


def test_cli_install_pi_rerun_does_not_claim_installed(cli):
    """A second `tortoise install pi` is a no-op: it must report the no-op and
    NOT claim it installed the extension.

    Mutation: print the pi success sentence unconditionally on the non-dry
    path (the re-run prints "already installed — nothing to do." AND "Pi
    capture extension installed" — the false-success class `--dry-run` already
    fixed) — the second stdout assertion turns RED on that one line."""
    run, _root, home = cli
    ext = (home / ".pi" / "agent" / "extensions"
           / capture_install.PI_EXTENSION_NAME)

    first = run("install", "pi")
    assert first.returncode == 0, first.stderr
    assert "Pi capture extension installed" in first.stdout, first.stdout
    before = ext.stat().st_mtime_ns

    second = run("install", "pi")

    assert second.returncode == 0, second.stderr
    assert "pi capture seam already installed" in second.stdout, second.stdout
    assert "Pi capture extension installed" not in second.stdout, second.stdout
    assert ext.stat().st_mtime_ns == before, "a re-run rewrote the extension"


def test_cli_install_claude_uninstall_discloses_the_live_capture_seam(cli):
    """`--uninstall` is scoped to the read-hook registration, so claude's
    capture seam stays live and the run must SAY so rather than printing only
    "Uninstalled volunteer-turn.sh".

    Mutation: drop the disclosure print after `_install_read_hook` (the output
    reads as a full uninstall while the capture scripts and their
    SessionStart/SessionEnd/UserPromptSubmit registrations remain live), or
    delete those artifacts (the disclosure becomes false) — either way this
    turns RED."""
    run, root, _home = cli
    first = run("install", "claude", "--dir", str(root))
    assert first.returncode == 0, first.stderr

    r = run("install", "claude", "--dir", str(root), "--uninstall")

    assert r.returncode == 0, r.stderr
    assert "Uninstalled volunteer-turn.sh" in r.stdout, r.stdout
    # The disclosure names the surviving seam and where it lives.
    assert "left in place" in r.stdout, r.stdout
    assert "session-start.sh" in r.stdout and "session-end.sh" in r.stdout, (
        r.stdout)
    # The disclosure must name EVERY surviving script: announcing two of three
    # reads as a complete accounting while the third's registration stays live
    # and unmentioned (#3963).
    assert "session-turn.sh" in r.stdout, r.stdout
    assert "settings.json" in r.stdout, r.stdout
    # ...and it is TRUE: only the read-hook half was removed.  EVERY capture
    # script survives, including the per-turn one (#3963).
    hooks = root / ".claude" / "hooks"
    assert (hooks / "session-start.sh").is_file()
    assert (hooks / "session-end.sh").is_file()
    assert (hooks / "session-turn.sh").is_file()
    cfg = _settings(root)["hooks"]
    assert "SessionStart" in cfg and "SessionEnd" in cfg, cfg
    # The read hook's REGISTRATION is gone.  Absence of the event KEY was only
    # ever a proxy for that: since #3963 the capture seam registers its own
    # per-turn hook on the SAME ``UserPromptSubmit`` event, and that one must
    # SURVIVE ``--uninstall`` (the disclosure promises the seam is left in
    # place) — so requiring the key to be absent now fails a CORRECT uninstall.
    read_cmds = [h.get("command")
                 for e in cfg.get("UserPromptSubmit", [])
                 for h in e.get("hooks", [])]
    assert not any("volunteer-turn.sh" in (c or "") for c in read_cmds), (
        f"the read hook was not removed: {read_cmds}")


def test_install_uninstall_help_does_not_overpromise(cli):
    """`tortoise install --help` must not describe `--uninstall` as removing
    "the hook registration", and must not claim the capture seam always survives.

    ⛔ The SECOND half is #15545's: the old string said the capture seam "is left
    in place" without qualification, which is true for Pi and FALSE for Hermes —
    whose `install hermes --uninstall` removes the plugin as well as the entry, by
    design (there is no separate Hermes capture switch). A user reading the shared
    help before uninstalling was told their capture seam survived a command that
    deletes it. The help now names the split.

    Mutation: revert either string — the bare "Remove the hook registration for
    the harness" promise, or the unqualified "the capture seam is left in place".
    """
    run, _root, _home = cli

    r = run("install", "--help")

    assert r.returncode == 0, r.stderr
    # argparse wraps help to the terminal width — compare unwrapped text.
    help_text = " ".join(r.stdout.split())
    assert "What happens to the CAPTURE seam is per harness" in help_text, help_text
    assert "Pi keeps its capture hook" in help_text, help_text
    assert "removes both the plugin and the `mcp_servers.tortoise` entry" in help_text, help_text
    assert "the capture seam is left in place" not in help_text, help_text
    assert "Remove the hook registration for the harness" not in help_text, (
        help_text)


# ── #3915: the capture-install contract is pinned against #3866 (parity) ─
# `capture_install` (installs the seam) and `hook_install` (status/upgrade)
# must answer "is this entry ours?" identically.  Since the fix they share ONE
# classifier (`hook_install._invokes_script`); these tests pin the observable
# contract across both modules so a future re-split cannot reintroduce a silent
# divergence — the pre-fix copy diverged on 10 of 21 command forms (a duplicate
# SessionEnd registration for `/bin/sh <hook>`, fail-open for `sudo -u <hook>`).


# (command, expected "ours?" verdict in BOTH modules).  The first 16 forms
# REALLY execute the hook ("ours"); the last 5 must stay foreign in both.  The
# expected verdict is asserted DIRECTLY — comparing the two call sites alone
# cannot give this test signal, because `capture_install._is_our_script_command`
# is a one-line delegation to `hook_install._invokes_script`, so both sides of
# the comparison move together under any mutation.
_CLASSIFIER_PARITY_FORMS = [
    # forms that REALLY execute the hook — "ours" in both modules
    (".claude/hooks/session-end.sh", True),
    ("bash .claude/hooks/session-end.sh", True),
    ("/bin/bash .claude/hooks/session-end.sh", True),
    ("/bin/sh .claude/hooks/session-end.sh", True),
    ("timeout 5 .claude/hooks/session-end.sh", True),
    ("timeout -s KILL 60 .claude/hooks/session-end.sh", True),
    ("nice -n 5 .claude/hooks/session-end.sh", True),
    ("xargs .claude/hooks/session-end.sh", True),
    ("sudo -u root .claude/hooks/session-end.sh", True),
    ("if true; then .claude/hooks/session-end.sh; fi", True),
    ("A=/x/y .claude/hooks/session-end.sh", True),
    ("env -u FOO .claude/hooks/session-end.sh", True),
    ("true; .claude/hooks/session-end.sh", True),
    ("bash -c 'true; .claude/hooks/session-end.sh'", True),
    ("2>/dev/null .claude/hooks/session-end.sh", True),
    ("$CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh", True),
    # forms that must stay FOREIGN in both modules
    ("cat .claude/hooks/session-end.sh", False),
    ("cat $CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh", False),
    ("command -v .claude/hooks/session-end.sh", False),
    ("sudo -u .claude/hooks/session-end.sh", False),  # path is sudo's -u VALUE
    ("vendor/.claude/hooks/session-end.sh", False),
]


def test_classifier_parity_with_hook_install(tmp_path):
    """`capture_install._is_our_script_command` and
    `hook_install._invokes_script` return the SAME verdict for every corpus
    form — and that verdict is the expected one.

    Mutation: make `hook_install._invokes_script` `return False` — the 16
    positive corpus forms RED here.  Asserting the expected verdict directly
    is what gives this test signal; the parity comparison alone is a
    self-identity assertion because `capture_install._is_our_script_command`
    delegates to the same function."""
    for command, expected in _CLASSIFIER_PARITY_FORMS:
        ours = capture_install._is_our_script_command(
            command, "session-end.sh", ".claude/hooks", tmp_path)
        theirs = hook_install._invokes_script(
            command, "session-end.sh", ".claude/hooks", tmp_path)
        assert ours is expected, (
            f"capture_install misclassified {command!r}: "
            f"got {ours}, expected {expected}")
        assert theirs is expected, (
            f"hook_install misclassified {command!r}: "
            f"got {theirs}, expected {expected}")
        assert ours == theirs, (
            f"classifier divergence on {command!r}: "
            f"capture_install={ours}, hook_install={theirs}")


#: (st_mode, expected "owner can execute it?" verdict) for the ONE shared
#: predicate.  ``0o111``/``0o100`` set the owner bit under different
#: spellings; ``0o755``/``0o700`` are ordinary install modes; ``0o601`` /
#: ``0o410`` are the modes where a NON-owner exec bit is the only exec bit and
#: ``st_mode & 0o111`` gives the WRONG answer; ``0o644``/``0o000`` agree under
#: either mask and therefore discriminate nothing.
_OWNER_EXEC_CORPUS = [
    (0o755, True), (0o700, True), (0o111, True), (0o100, True),
    (0o644, False), (0o601, False), (0o410, False), (0o000, False),
]


def test_owner_exec_predicate_reads_only_the_owners_bit():
    """``hook_install._has_owner_exec_bit`` is the one definition of "can the
    harness run this hook?" — the OWNER's bit, not any exec bit.

    Mutation: revert it to ``st_mode & 0o111`` — the ``0o601`` and ``0o410``
    corpus entries RED (it reports True where the owner cannot execute the
    hook); treat it as ``st_mode & stat.S_IXGRP | st_mode & stat.S_IXOTH`` —
    the same two RED.  The expected verdict is asserted DIRECTLY, so the test
    has signal independent of the delegation (comparing the two call sites
    alone would move together under any mutation)."""
    for mode, expected in _OWNER_EXEC_CORPUS:
        got = hook_install._has_owner_exec_bit(mode)
        assert got is expected, (
            f"_has_owner_exec_bit({mode:o}) = {got}, expected {expected}")


def test_capture_install_delegates_the_owner_exec_predicate(tmp_path, monkeypatch):
    """`capture_install`'s exec-bit repair asks
    `hook_install._has_owner_exec_bit` instead of spelling the mask again —
    the same one-definition rule the classifier and command-dict helpers
    follow.

    Signal: force the shared predicate to say "has the owner exec bit" for a
    `0o601` hook, where the owner CANNOT execute it.  If the two surfaces
    share one definition, the capture installer now reads the hook as
    installed and does nothing; if `capture_install` kept its own
    `st_mode & stat.S_IXUSR` test, the hook is still repaired and
    ``res.changed`` stays True → RED.  A second pass without the patch pins
    the un-patched behaviour (the hook IS repaired), so the first pass is not
    vacuously green.

    Mutation: replace the delegated call with a local ``dst.stat().st_mode &
    stat.S_IXUSR`` — the first pass REDs."""
    install_capture("claude", root=tmp_path)
    hook = tmp_path / ".claude" / "hooks" / "session-end.sh"
    os.chmod(hook, 0o601)

    monkeypatch.setattr(hook_install, "_has_owner_exec_bit",
                        lambda st_mode: True)
    res = install_capture("claude", root=tmp_path)
    assert res.ok, res.error
    assert res.changed is False, (
        "capture_install ignored the shared exec-bit predicate and repaired "
        "the hook on its own mask")
    assert (hook.stat().st_mode & 0o777) == 0o601

    monkeypatch.undo()
    res = install_capture("claude", root=tmp_path)
    assert res.ok, res.error
    assert res.changed is True, "the real predicate no longer repairs 0o601"
    assert os.access(hook, os.X_OK)


def test_entry_shape_gate_reads_only_nested_typed_command_handlers(tmp_path):
    """The installer's entry reader accepts ONLY the shape Claude Code
    actually executes — a matcher entry whose ``hooks`` ARRAY holds typed
    ``{"type": "command", "command": …}`` dicts.

    Everything the harness silently IGNORES (a flat ``{type, command}`` at the
    event level, a handler missing its ``type``, a non-string command, a
    non-array ``hooks``) must NOT be read as an existing registration — the
    installer would otherwise "repair" an entry Claude Code never runs and
    leave the project capturing nothing while reporting success (#3866).

    Mutation: make ``hook_install._entry_command_dicts`` (which
    ``capture_install._our_command_dicts`` delegates to) return a flat
    event-level entry as ours — ``return [entry]`` instead of ``[]`` — and the
    flat case REDs; make ``_ok`` stop checking ``item.get("type")`` and the
    untyped case REDs."""
    hooks_dir = ".claude/hooks"
    ours = {"type": "command", "command": ".claude/hooks/session-end.sh",
            "timeout": 60}
    foreign = {"type": "command",
               "command": "vendor/.claude/hooks/session-end.sh"}

    def read(entry):
        return capture_install._our_command_dicts(
            entry, "session-end.sh", hooks_dir, tmp_path)

    # Not entries at all.
    assert read(None) == []
    assert read("session-end.sh") == []
    # A flat ``{type, command}`` at the EVENT level: ignored by Claude Code.
    assert read({"type": "command",
                 "command": ".claude/hooks/session-end.sh"}) == []
    # A handler missing its ``type``.
    assert read({"matcher": "", "hooks": [
        {"command": ".claude/hooks/session-end.sh"}]}) == []
    # A non-string command.
    assert read({"matcher": "", "hooks": [
        {"type": "command", "command": 5}]}) == []
    # ``hooks`` is not an array.
    assert read({"hooks": {"type": "command",
                           "command": ".claude/hooks/session-end.sh"}}) == []
    # A foreign path at the same basename is somebody else's hook.
    assert read({"matcher": "", "hooks": [dict(foreign)]}) == []
    # Positive control: a properly nested typed entry IS read — and EVERY
    # child is inspected, not just the first (ours may sit behind a foreign
    # hook, and one left untimed is cancelled at the 1.5 s default).
    assert read({"matcher": "", "hooks": [dict(foreign), dict(ours)]}) == [ours]
    assert read({"matcher": "", "hooks": [dict(ours), dict(ours)]}) == [
        ours, ours]


def test_install_then_status_is_clean_and_upgrade_is_a_no_op(tmp_path):
    """An install this module produces is one `tortoise hooks status` reads as
    current, and `tortoise hooks upgrade` changes nothing.

    Mutation: emit a settings shape #3866 classifies as foreign (flat
    event-level `{type, command}`, a missing `type`, a foreign path) —
    `detect_install` then reports `missing-hook-entry` and this REDs."""
    res = install_capture("claude", root=tmp_path)
    assert res.ok, res.error

    assert hook_install.detect_install(tmp_path, "claude") == [], (
        "the installer produced state the drift detector calls drifted")
    upgrade = hook_install.upgrade_install(tmp_path, "claude")
    assert upgrade.refused is None, upgrade.refused
    assert upgrade.actions == [], (
        f"upgrade was not a no-op on a fresh install: {upgrade.actions}")

    again = install_capture("claude", root=tmp_path)
    assert again.ok and again.changed is False, (
        "re-installing over a status-current install was not a clean no-op")


def test_upgrade_then_install_agrees_in_the_other_direction(tmp_path):
    """The reverse direction: after #3866's `upgrade_install` repairs a stale
    install, `capture_install` is itself a clean no-op.

    Mutation: emit or expect a settings/script shape the two modules disagree
    on — the installer rewrites what upgrade just repaired (changed=True)."""
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    # A stale, unversioned copy (the pre-#3795 population — it must still LOOK
    # like a Tortoise hook, or upgrade refuses it as foreign) + a timeoutless
    # registration: upgrade repairs both halves.
    for name in ("session-start.sh", "session-end.sh"):
        (hooks / name).write_text("#!/bin/sh\n# tortoise session capture\nexit 0\n")
        os.chmod(hooks / name, 0o644)
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {
            "SessionStart": [{"matcher": "", "hooks": [
                {"type": "command",
                 "command": ".claude/hooks/session-start.sh"}]}],
            "SessionEnd": [{"matcher": "", "hooks": [
                {"type": "command",
                 "command": ".claude/hooks/session-end.sh"}]}],
        }}))

    upgrade = hook_install.upgrade_install(tmp_path, "claude")
    assert upgrade.refused is None, upgrade.refused
    assert upgrade.actions, "upgrade repaired nothing on a stale install"

    # #15816: upgrade_install intentionally keeps absent optional inject-only
    # hooks (volunteer-turn.sh) absent, so install_capture with
    # introduce_read_seam=False agrees with upgrade_install (changed=False),
    # whereas fresh install_capture(..., introduce_read_seam=True) adds it.
    res = install_capture("claude", root=tmp_path, introduce_read_seam=False)
    assert res.ok, res.error
    assert res.changed is False, (
        f"installer rewrote a state upgrade had just repaired: {res.actions}")


@pytest.mark.parametrize("command", [
    "cat .claude/hooks/session-end.sh",
    "cat $CLAUDE_PROJECT_DIR/.claude/hooks/session-end.sh",
    "command -v .claude/hooks/session-end.sh",
    "vendor/.claude/hooks/session-end.sh",
    "sudo -u .claude/hooks/session-end.sh",
])
def test_foreign_shapes_are_not_ours_in_both_modules(tmp_path, command):
    """The shapes #3866 classifies as NOT ours are not "repaired" here either
    — repairing one would leave the project capturing nothing while reporting
    success.

    Mutation: accept any token naming our basename (a timeout is stamped on a
    foreign command and no real registration is appended)."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{"matcher": "",
        "hooks": [{"type": "command", "command": command,
                   "timeout": 60}]}]}}))

    install_capture("claude", root=tmp_path)

    entries = _settings(tmp_path)["hooks"]["SessionEnd"]
    foreign = [h for e in entries for h in e.get("hooks", [])
               if h.get("command") == command]
    assert len(foreign) == 1, "the foreign entry was dropped"
    assert len(entries) == 2, (
        f"no proper registration appended for a foreign command: {entries}")
    ours = [h for e in entries for h in e.get("hooks", [])
            if h.get("command") == ".claude/hooks/session-end.sh"]
    assert len(ours) == 1 and ours[0]["timeout"] == CLAUDE_TIMEOUT
    assert hook_install.detect_install(tmp_path, "claude") == []


def test_non_dict_hooks_is_refused_by_both_modules_and_blocks_merge_delegation(
        tmp_path):
    """A ``settings.json`` whose top level IS a JSON object but whose
    ``"hooks"`` is NOT one is refused by the installer (bytes untouched) and
    reported by ``hooks status`` as a MANUAL fix — the two modules agree, so
    neither may claim it repairable.

    It also pins WHY ``merge_capture_hooks`` is the one half not delegated to
    #3866's ``_merge_settings`` — the delegation #3915 preferred.  That
    function has no refusal arm for a non-dict ``"hooks"``: it REPLACES the
    user's value with ``{}`` and merges into the replacement, so delegating
    the merge would route both harnesses through the clobbering arm and lose
    the installer's never-clobber contract (the class
    ``test_claude_install_refuses_to_clobber_invalid_settings`` pins for
    unparsable JSON).  The shared classifier / entry reader / predicates plus
    this pin keep the surfaces in step instead.

    Mutation: delegate ``merge_capture_hooks`` to ``_merge_settings`` (or drop
    its ``"hooks" is not a JSON object`` refusal) — the refusal and
    bytes-unchanged assertions RED.  If ``_merge_settings`` ever GROWS a
    non-dict refusal the asymmetry block REDs as well: that is a signal to
    revisit the delegation decision, not to delete the pin.
    """
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    original = json.dumps({"hooks": [], "keep": "me"}, indent=2)
    target.write_text(original)

    res = install_capture("claude", root=tmp_path)

    assert not res.ok, "a non-object 'hooks' was silently merged into"
    assert "not a JSON object" in res.error, res.error
    assert target.read_text() == original, "the user's file was modified"

    # `hooks status` calls the same document a MANUAL fix and `hooks upgrade`
    # refuses it, so the installer's refusal cannot mask a state the repair
    # path would happily rewrite.
    manual = {f.kind for f in hook_install.detect_install(tmp_path, "claude")
              if hook_install.is_manual_fix(f.kind)}
    assert "unreadable-settings" in manual, manual
    assert hook_install.upgrade_install(tmp_path, "claude").refused is not None
    assert target.read_text() == original

    # The concrete case that blocks delegating the MERGE (not the matchers):
    # `_merge_settings` has no refusal arm — it clobbers the non-dict value.
    data = {"hooks": [], "keep": "me"}
    changed = hook_install._merge_settings(
        hook_install.get_layout("claude"), data, [], tmp_path)
    assert changed is True
    assert data["hooks"] != [], (
        "_merge_settings now respects a non-dict 'hooks' — if it grew the "
        "refusal, merge delegation is worth revisiting (see the docstring)")


def test_float_timeout_parity_between_install_and_status(tmp_path):
    """A float timeout is preserved by BOTH sides: the installer leaves 120.0
    alone and #3866 neither reports it as drift nor lowers it on upgrade.

    Mutation: restore the int-only predicate in `hook_install`'s
    `_settings_findings`/`_merge_settings` — status reports
    `settings-no-timeout` and upgrade rewrites 120.0 → 60."""
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"hooks": {"SessionEnd": [{"matcher": "",
        "hooks": [{"type": "command",
                   "command": ".claude/hooks/session-end.sh",
                   "timeout": 120.0}]}]}}))

    res = install_capture("claude", root=tmp_path)
    assert res.ok, res.error
    inner = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert inner["timeout"] == 120.0, "the installer lowered a float timeout"

    findings = hook_install.detect_install(tmp_path, "claude")
    assert not [f for f in findings
                if f.kind in ("settings-no-timeout",
                              "settings-low-timeout")], (
        f"status treats the preserved float as drift: {findings}")
    upgrade = hook_install.upgrade_install(tmp_path, "claude")
    assert upgrade.refused is None, upgrade.refused
    after = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert after["timeout"] == 120.0, (
        f"upgrade lowered the float timeout: {upgrade.actions}")


def test_the_enabled_rearm_never_invents_a_key_in_an_event_keyed_document(tmp_path):
    """#15626 review 2 finding 5: `"enabled": false` is a NAMED-hook concept.

    Antigravity keys `hooks.json` by hook name (`{"tortoise": {…}}`), so our
    registration can sit in the file switched OFF without being removed. The
    event-keyed documents (Claude/Codex/Cursor) have no such sibling — their
    `hooks` value IS the event map — so `_merge_settings` must not read one
    there: an ungated re-arm invents a field the harness never writes, reports
    "re-enabled" over a hook that was never off, and `hooks upgrade` then
    writes it into the user's `settings.json`.

    Mutation: drop the `_named_hook_disabled(layout, data)` gate (go back to
    `hooks.get("enabled") is False`) — this REDs on the surviving `False`.
    """
    data = {"hooks": {"enabled": False}}
    actions: list[str] = []
    hook_install._merge_settings(
        hook_install.get_layout("claude"), data, actions, tmp_path)
    assert data["hooks"]["enabled"] is False, (
        "the re-arm rewrote an `enabled` key in an event-keyed document")
    assert not [a for a in actions if "re-enabled" in a], (
        f"reported re-enabling a hook the harness cannot disable: {actions}")

    # …while the NAMED shape still re-arms (the drift repair it exists for).
    named = {"tortoise": {"enabled": False}}
    layout = hook_install.get_layout("antigravity")
    named_actions: list[str] = []
    hook_install._merge_settings(layout, named, named_actions, tmp_path)
    assert named["tortoise"]["enabled"] is True, (
        "a disabled named hook must be re-armed by its repair path")
    assert any("re-enabled" in a for a in named_actions), named_actions


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_timeout_is_never_a_budget(tmp_path, literal):
    """A JSON ``NaN``/``Infinity`` timeout is not a budget on ANY surface.

    ``json.loads`` accepts a bare ``NaN``/``Infinity`` literal, and the float
    arm of ``_is_timeout_budget`` accepts it too, so a non-finite value read as
    "already budgeted": ``nan < 60`` is False, meaning the low-timeout check
    missed it as well, ``hooks status`` reported nothing, ``hooks upgrade``
    refused to lower it, and the installer preserved it — leaving the hook on
    Claude Code's 1.5 s default, the exact fail-open the ``timeout`` exists to
    prevent (the int-only predicate this float arm replaced flagged it).

    Mutation: drop the ``math.isfinite(value)`` clause — every assertion below
    turns RED and the ``nan`` ends up on disk."""
    settings = ('{"hooks": {"SessionEnd": [{"matcher": "", "hooks": '
                '[{"type": "command", "command": '
                '".claude/hooks/session-end.sh", "timeout": ' + literal
                + '}]}]}}')

    # 1. hooks status — the non-finite value is drift, not a budget.
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(settings)
    findings = hook_install.detect_install(tmp_path, "claude")
    assert [f for f in findings if f.kind == "settings-no-timeout"], (
        f"status accepted a {literal} timeout: {findings}")

    # 2. hooks upgrade — it is rewritten to the required budget.
    upgrade = hook_install.upgrade_install(tmp_path, "claude")
    assert upgrade.refused is None, upgrade.refused
    after = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert after["timeout"] == CLAUDE_TIMEOUT, (
        f"upgrade left a {literal} timeout in place: {upgrade.actions}")

    # 3. the installer — the same, into a fresh project.
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "settings.json").write_text(settings)
    res = install_capture("claude", root=proj)
    assert res.ok, res.error
    merged = _settings(proj)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert merged["timeout"] == CLAUDE_TIMEOUT, (
        f"the installer preserved a {literal} timeout: {res.actions}")
    assert math.isfinite(merged["timeout"]), merged

    # ...and the shared predicate itself, which is the single gate all three
    # surfaces read (last, so a regression reports the SURFACE that failed).
    assert not hook_install._is_timeout_budget(float(literal)), (
        f"_is_timeout_budget accepted {literal}")


def test_int_timeout_larger_than_a_double_is_never_a_budget(tmp_path):
    """A JSON integer too large for a double is not a budget on ANY surface,
    and the predicate must return a verdict instead of raising.

    ``json.loads`` parses an integer literal of any magnitude as an
    arbitrary-precision ``int`` (no float coercion), and ``math.isfinite``
    coerces to a C double, so a >308-digit ``timeout`` raises
    ``OverflowError`` out of ``hooks status``, ``hooks upgrade`` and
    ``install_capture`` — a CLI traceback on valid JSON, and a regression the
    float non-finite gate introduced.

    Mutation: restore the bare ``and math.isfinite(value)`` return — the
    predicate call raises ``OverflowError`` and every surface below dies
    rather than rewriting the value to 60."""
    huge = 10 ** 400
    settings = json.dumps({"hooks": {"SessionEnd": [{"matcher": "", "hooks": [
        {"type": "command", "command": ".claude/hooks/session-end.sh",
         "timeout": huge}]}]}})

    # 1. the shared predicate itself — a verdict, not an exception.
    assert hook_install._is_timeout_budget(huge) is False

    # 2. hooks status — drift, not a budget.
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(settings)
    findings = hook_install.detect_install(tmp_path, "claude")
    assert [f for f in findings if f.kind == "settings-no-timeout"], (
        f"status accepted a >double-int timeout: {findings}")

    # 3. hooks upgrade — rewritten to the required budget.
    upgrade = hook_install.upgrade_install(tmp_path, "claude")
    assert upgrade.refused is None, upgrade.refused
    after = _settings(tmp_path)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert after["timeout"] == CLAUDE_TIMEOUT, (
        f"upgrade left a >double-int timeout in place: {upgrade.actions}")

    # 4. the installer — the same, into a fresh project.
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "settings.json").write_text(settings)
    res = install_capture("claude", root=proj)
    assert res.ok, res.error
    merged = _settings(proj)["hooks"]["SessionEnd"][0]["hooks"][0]
    assert merged["timeout"] == CLAUDE_TIMEOUT, (
        f"the installer preserved a >double-int timeout: {res.actions}")


# ── the seam map is one map (drift guards) ──────────────────────────────


def test_capture_seam_matches_the_dashboard_seam_map_and_timeout():
    """The dashboard's copy-paste block and the installer must not drift.

    Mutation: change ``HARNESS_CAPTURE_SEAM.claude`` (or the emitted timeout)
    in ``harnesses.js`` without updating the installer — the two surfaces then
    disagree about what "installed" means."""
    src = _DASHBOARD.read_text(encoding="utf-8")
    block = re.search(r"export const HARNESS_CAPTURE_SEAM = \{(.*?)\n\}",
                      src, re.DOTALL)
    assert block, "HARNESS_CAPTURE_SEAM not found in harnesses.js"
    declared = dict(re.findall(r"(\w[\w-]*):\s*'([^']+)'", block.group(1)))
    assert declared == CAPTURE_SEAM
    # The timeout must be pinned in the CAPTURE block specifically: asserting
    # the substring against the whole file is satisfied by HARNESS_INSTALL's
    # own copy, so mutating the capture instruction alone would leave this
    # GREEN (a drift guard that cannot RED the drift it exists to catch).
    capture = re.search(r"export const HARNESS_CAPTURE_INSTALL = \{(.*?)\n\}",
                        src, re.DOTALL)
    assert capture, "HARNESS_CAPTURE_INSTALL not found in harnesses.js"
    claude_block = re.search(r"claude:\s*`(.*?)`\s*,", capture.group(1),
                             re.DOTALL)
    assert claude_block, "HARNESS_CAPTURE_INSTALL.claude not found"
    fragment = claude_block.group(1)
    # EVERY timeout in the capture fragment must equal the installer's, and the
    # fragment must register BOTH scripts — a single `"timeout": 60` substring
    # check passes while the sibling script's timeout has drifted to anything.
    timeouts = re.findall(r'"timeout":\s*(\d+)', fragment)
    # Derive the expectation from the installer's OWN declaration (#3971): a
    # hardcoded count cannot see a script the installer ships but the dashboard
    # never registers — it stays GREEN while the copy-paste block is missing a
    # hook entirely, which is exactly the drift this guard exists to catch.
    expected_timeouts = [str(budget) for _, _, budget in CLAUDE_CAPTURE_HOOKS]
    assert len(timeouts) == len(CLAUDE_CAPTURE_HOOKS), (
        f"the dashboard capture block declares {len(timeouts)} timeout(s), "
        f"expected one per script ({len(CLAUDE_CAPTURE_HOOKS)})")
    assert timeouts == expected_timeouts, (
        f"the dashboard capture block emits timeout(s) {timeouts}, expected "
        f"{expected_timeouts} — the installer and the copy-paste block "
        "disagree")
    for script_name, event, _ in CLAUDE_CAPTURE_HOOKS:
        assert f".claude/hooks/{script_name}" in fragment, (
            f"the dashboard capture block never registers {script_name} "
            f"({event})")


def test_installer_declares_registers_and_detects_one_script_set():
    """The three surfaces that define a Claude install must name the SAME set.

    ``CLAUDE_CAPTURE_HOOKS`` (what is copied + registered), ``CLAUDE_SCRIPTS``
    (the copy loop's list), and ``hook_install``'s layout — what
    ``detect_install`` demands and ``upgrade_install`` repairs — are three
    separate surfaces, and nothing pinned them together (#3971 merge): the
    installer copied TWO scripts while the layout demanded THREE, so a fresh
    install was reported by detection as ``missing-script: session-turn.sh``
    — broken by construction, and nothing could name the cause.

    Mutation: hardcode ``CLAUDE_SCRIPTS`` back to the pair (the copy leg REDs)
    or drop the ``session-turn.sh`` spec from the layout (the detect leg REDs).
    LEGITIMATE GREEN: adding a script to ``CLAUDE_CAPTURE_HOOKS`` AND the
    layout — which is how the per-turn hook was declared.
    """
    layout = hook_install.get_layout("claude")
    declared = [(name, event) for name, event, _ in CLAUDE_CAPTURE_HOOKS]
    assert list(capture_install.CLAUDE_SCRIPTS) == [n for n, _ in declared], (
        "CLAUDE_SCRIPTS drifted from CLAUDE_CAPTURE_HOOKS — the installer "
        f"copies {list(capture_install.CLAUDE_SCRIPTS)} while the seam "
        f"declares {[n for n, _ in declared]}")
    assert [(s.name, s.event) for s in layout.scripts] == declared, (
        "the layout detect_install uses names different (script, event) "
        f"pairs than the installer registers: "
        f"{[(s.name, s.event) for s in layout.scripts]} vs {declared}")
    assert [s.timeout for s in layout.scripts] == [
        t for _, _, t in CLAUDE_CAPTURE_HOOKS], (
        "the layout's per-script budgets differ from CLAUDE_CAPTURE_HOOKS — "
        "detect/upgrade then disagree about a script whose budget is not the "
        "default")


def test_a_fresh_claude_install_is_reported_complete(tmp_path):
    """The observable the merge broke: install, then ASK detection.

    Mutation: make the installer skip one ``CLAUDE_CAPTURE_HOOKS`` script (the
    #3971 defect) → ``detect_install`` returns a blocking ``missing-script``
    finding → RED.
    """
    install_capture("claude", root=tmp_path)

    assert hook_install.detect_install(tmp_path, "claude") == []
    # The per-turn hook (#3963) landed under its OWN event and its OWN budget —
    # not silently rendered as a second SessionEnd at the 60 s default.
    inner = [h for e in _settings(tmp_path)["hooks"]["UserPromptSubmit"]
             for h in e.get("hooks", [])]
    assert {"type": "command", "command": ".claude/hooks/session-turn.sh",
            "timeout": CLAUDE_PER_TURN_TIMEOUT} in inner, inner


def test_every_capture_artifact_ships_in_the_wheel():
    """``tortoise install`` resolves its artifacts from the PACKAGE, so a wheel
    missing one fails the install at runtime.  Evaluates the declared
    ``package-data`` globs against the real tree.

    Mutation: remove ``pi-hooks/tortoise-capture.ts`` from
    ``[tool.setuptools.package-data]`` (the Pi install fails on a wheel)."""
    with open(_REPO_ROOT / "pyproject.toml", "rb") as fh:
        data = tomllib.load(fh)
    patterns = data["tool"]["setuptools"]["package-data"]["tortoise"]

    def covered(relative: str) -> bool:
        return any(fnmatch.fnmatch(relative, pattern) for pattern in patterns)

    for harness, artifact in CAPTURE_SEAM.items():
        rel = str(Path(artifact).relative_to("tortoise"))
        assert covered(rel), (
            f"{harness}: {artifact} is not matched by any package-data pattern "
            f"{patterns} — a wheel install would not ship it")

    # ``CAPTURE_SEAM["claude"]`` names only ``session-end.sh``, but the
    # installer resolves EVERY ``CLAUDE_SCRIPTS`` entry — a glob narrowed to
    # the one artifact in the seam map leaves a wheel whose
    # ``session-start.sh`` is missing (the install then fails on the user's
    # machine, not in CI).
    claude_artifacts = [f"tortoise/claude-hooks/{name}"
                        for name in capture_install.CLAUDE_SCRIPTS]
    assert len(claude_artifacts) >= 2, (
        "CLAUDE_SCRIPTS declares fewer scripts than the installer needs:"
        f" {capture_install.CLAUDE_SCRIPTS}")
    for artifact in claude_artifacts:
        rel = str(Path(artifact).relative_to("tortoise"))
        assert covered(rel), (
            f"{artifact} is not matched by any package-data pattern "
            f"{patterns} — a wheel install would fail resolving it")

    # #3515: the store-sync backstop is run FROM THE PACKAGE (`tortoise
    # store-sync` executes `worker_path()`), not copied by an installer, so it
    # is deliberately not a `CAPTURE_SEAM` entry and the seam loop above cannot
    # reach it. A wheel without either file makes the recovery sweep answer
    # `worker_status: "worker_missing"` on the one production invocation, which
    # the extension spawns with `stdio: "ignore"` — silent, on the failure this
    # sweep exists to prevent. The guard MUST evaluate the wheel patterns:
    # `test_store_sync_worker.py::test_the_worker_artifact_exists_…` asserts on
    # GIT-TRACKED source paths, so it stays green with both `package-data` rows
    # deleted and covers nothing here (the vacuous-guard class of #1349/#2938).
    for rel in ("pi-hooks/store-sync.ts", "pi-hooks/cursor-store.ts"):
        assert covered(rel), (
            f"{rel} is not matched by any package-data pattern {patterns} — a "
            "wheel install would ship a `tortoise store-sync` that cannot run")
        assert (_REPO_ROOT / "tortoise" / rel).is_file(), (
            f"{rel} is declared as package data but does not exist")

    # #2119 review finding 1 (BLOCKING): the read seam is the SECOND artifact an
    # installer copies, and the seam loop above iterates `CAPTURE_SEAM`, which
    # names one artifact per harness — so a wheel missing
    # `tortoise-volunteer.ts` failed the install on a USER's machine ("shipped
    # Pi read seam not found … broken package?") after already writing the
    # capture artifact, and NOTHING in this repo redded. The registry is the one
    # declaration of every shipped artifact, so the guard iterates IT rather
    # than a second hand-written list (a list is what missed them).
    for harness, contract in hook_install.ARTIFACT_CONTRACTS.items():
        if contract.volunteer_source is None:
            continue
        rel = str(contract.volunteer_source.relative_to(_REPO_ROOT / "tortoise"))
        assert covered(rel), (
            f"{harness}: {contract.volunteer_source} is not matched by any "
            f"package-data pattern {patterns} — `tortoise install {harness}` "
            "would fail resolving the read seam on a wheel install")
        assert contract.volunteer_source.is_file(), (
            f"{harness}: {contract.volunteer_source} is declared as the read "
            "seam but does not exist")


# The shipped install-contract generations, one per wizard-offered harness.
# The marker is what makes a stale installed seam detectable, so it MUST be
# bumped when what the seam writes changes, and bumping must be DELIBERATE.
# Pinning the values here, ONCE, is what makes a revert RED (a silently reverted
# marker mis-classifies current installs as stale, or stale ones as current) and
# makes the next bump a deliberate edit of this table.  A literal at each
# install assertion does neither: it goes stale silently, which is exactly how
# #4314 left two red assertions behind.
# claude 5→6 is the #3615 consent gate merged over main's 5 (the hooks changed
# behaviour again, so an already-installed copy must read as stale).
# claude 6→7 is the #3797 hook-run observation: the hooks changed behaviour
# once more — `session-start.sh` now writes the local hook-run record — so an
# already-installed copy must read as stale, or the record never reaches it.
# claude 7→8 is #4041: `session-start.sh` now RENDERS the capture breadcrumb to
# stdout (which Claude Code injects), so the hooks changed behaviour again and
# an already-installed copy is stale by construction. The sibling scripts carry
# the same marker because the layout declares ONE generation
# (`contract_version` returns None when they disagree).
# claude 8→9 is #5838: the two breadcrumb kinds now occupy SEPARATE slots, so an
# inert install can no longer destroy a live quota/network refusal.  (Later,
# #15816 brought `volunteer-turn.sh` into `HarnessLayout.scripts` under the same
# shared `tortoise-hook-version` contract generation.)
# codex/cursor were ALREADY at 3 on main (#5919, the redirection fix) and that
# change's slot split moved no number for them.  Cursor later moved 3→4 under
# #2122 (the sessionStart injection half, see the table comment below); codex
# stays at 3.
# pi 1 is the FIRST generation of the Pi seam's contract (#4680): the seam is a
# TypeScript extension rather than a shell hook, so it has no `HarnessLayout` —
# its contract is carried by `hook_install.ARTIFACT_CONTRACTS['pi']`.  Before
# #4680 the Pi seam carried no marker at all, which is why a two-week-old
# installed copy read as merely UNVERIFIABLE while capturing the old logic.
# pi 1→2 is #4897 (landed on main): `extractTurns` now marks a turn it clips
# instead of cutting it silently, so the bytes the seam POSTs changed and every
# installed generation-1 copy must read as stale.  The branch predates it, so
# this number comes from main, not from #5838.
# cursor 3→4 is #2122: the Cursor seam gained a SECOND script —
# `session-start.sh`, Cursor's `sessionStart` cold-context injection
# (`additional_context`), the one push seam Cursor's hook reference documents
# (its per-turn `beforeSubmitPrompt` output is `{continue, user_message}` —
# observe/block, no injection).  Cursor grades its seam as ONE generation, so
# BOTH shipped scripts carry 4, and an installed generation-3 copy (session-end
# only) must read as stale to receive the injection half.  The drift detector
# also flags the missing script/entry on its own, so the bump is what carries
# the change to an install whose bytes are frozen at generation 3.
# #4848 and main's #6388/#10216 bumps are INDEPENDENT and both apply: `pi`
# moved 14→15 on main (the capture spool's rank-by-class cap) while claude,
# codex and cursor moved here (the `tortoise-interp-guard` block).  Taking
# either side alone would pin `pi` to a generation main has already passed and
# leave the shell seams accepting an interpreter they cannot run.
# The three shell-seam numbers below were bumped on main by #15973 (`294aad4`)
# without updating this table (the pre-existing main red tracked by #15876);
# claude was left at 15 while the shipped scripts carried 16.
# #2124 then moved claude 16→17 (the Devin seam: `TORTOISE_INJECT=0` no longer
# short-circuits the user-turn spool for devin), and #8109 moved cursor 13→14
# (the throttled `postToolUse` additional_context seam).
_EXPECTED_INSTALL_CONTRACT = {
    "claude": 18,
    "codex": 9,
    "cursor": 15,
    # #15607: the Antigravity seam's FIRST generation —
    # both of its scripts carry the same number (the
    # pair is graded as one contract, like Cursor's).
    # #16022 then moved 1→2 on a PROSE-ONLY edit (the
    # header stopped claiming the schema was
    # undocumented): `hook_install`'s detector compares
    # BYTES, so an installed generation-1 copy carrying
    # the old comment would otherwise be accused of
    # being a LOCAL EDIT it never made.
    # #16076 (Slice 2b) moved 2→3: the SessionStart
    # probe now carries `--scope` + `--dir`, so the
    # pair bumps together to carry the new behaviour
    # to already-installed hosts.
    # #15820 moved 3→4: wired live SessionStart digest
    # injection (`injectSteps`) and PreInvocation
    # per-turn recall (`volunteer-turn.sh`), so all
    # three Antigravity hooks bump together.
    # #17734 moves 4→5 for wrapped turn prompts.
    # #17757 moved 5→6 for local Stop spooling and idle-debounced drain.
    "antigravity": 6,
    "pi": 52,
}


# Antigravity ships these scripts together. Keep each released generation frozen.
_ANTIGRAVITY_GENERATION_DIGESTS = {
    5: {
        "session-end.sh": "3cb18a208fa2a5d39c97f4844f7a749f9b819161394803e487ebbf072a695c38",
        "session-start.sh": "fca998cc3105994f80a40dd7677e3ebc25bc6e4809b5131daf75d76bd033c2a3",
        "volunteer-turn.sh": "a374d52e254f14752ee8dfbbfbf1aadca2bb6e53447d6bcac9bca6e5a2ff77b2",
    },
    6: {
        "session-end.sh": "d870ff734377af32bc27ae273ce49305eb64249eff3870cc8e16ac68b0f9a1ae",
        "session-start.sh": "a8c094f724ac9e0e02f29d27af2f24f037d411c64b10b240a40595c152511a29",
        "volunteer-turn.sh": "429d88a7843e8c67c3f17832339baaaabb0da15283b5b49529ee6c0b31172d43",
    },
}


@pytest.mark.parametrize("harness", sorted(_EXPECTED_INSTALL_CONTRACT))
def test_shipped_install_contract_generations(harness):
    """#4314 changes what an installed hook writes (a capture-error breadcrumb)
    and what the installer records, so every shipped generation moved — claude
    3→4, codex 1→2, cursor 1→2.  #3971 then changed the claude hooks'
    BEHAVIOUR again (the CWE-427 sys.path scrub), so claude moved 4→5: an
    already-installed copy must be detected as stale, otherwise the security
    fix never reaches it.  #3797 changed the claude hooks' BEHAVIOUR once
    more (session-start.sh now writes the local hook-run observation that
    lets an installed-but-unconfigured install report that it RAN), so claude
    moved 6→7 — the bump is what carries it to already-installed hosts, whose
    hook bytes are frozen at install time.  #4041 changed the claude hooks'
    BEHAVIOUR once more (session-start.sh now RENDERS the capture breadcrumb to
    stdout, which Claude Code injects into the session context), so claude
    moved 7→8 — again the bump is what carries the new behaviour to an
    already-installed copy.  #5838 changed the claude hooks' BEHAVIOUR once
    more (the two breadcrumb kinds now occupy SEPARATE slots, so an inert
    install cannot overwrite a live capture-failure refusal), so claude moved
    8→9.  #4197 changed the claude hooks' BEHAVIOUR once more (session-end.sh
    now forwards `--transcript-path`, so a store-only deferral records the
    DURABLE project transcript instead of the `mktemp` file its own `trap`
    deletes), so claude moved 9→10 — and that bump is what carries the fix to
    already-installed hosts, whose hook bytes are frozen at install time and
    whose ledger entries would otherwise stay permanently un-processable.
    #3796 changed the claude hooks' BEHAVIOUR once more (session-start.sh now
    DISPATCHES the install-probe beacon in the background and reaps it after the
    digest, instead of serializing the POST behind a digest this script does not
    bound; discovery is also resolved exactly once into three pre-initialised
    variables), so claude moved 10→11.  The bump is again the ONLY thing that
    carries the new dispatch order to an already-installed host: its hook bytes
    are frozen at install time, so without it every existing install keeps
    serializing the beacon behind the digest forever while
    `tortoise hooks status` reports it current.
    The codex seam took the same slot split and its marker was already at 3 on
    main (#5919), so NO number moved for it: a stale codex install is caught by
    the installed-copy byte comparison (`modified-script`), not by a generation
    bump.  #4848 changed the BEHAVIOUR of every shell seam that resolves an
    interpreter (the byte-identical `tortoise-interp-guard` block: a candidate
    that holds `tortoise/` but cannot be RUN is now refused instead of run under
    an unversioned `python3`, which on a stock macOS host is 3.9 and cannot
    import the package), so claude 11→12, codex 3→4 and cursor 4→5.  The bump is
    again what carries the guard to an already-installed host, whose hook bytes
    are frozen at install time — without it that host keeps accepting an
    unusable checkout and keeps reporting the capture as merely quiet.  Cursor also started at 3, then moved 3→4 under #2122 (the
    sessionStart injection half — see the table comment above).  `pi` moved 1→2 on
    main under #4897, which this branch predates, so 2 is main's number and not
    a #5838 bump; #5109 then moved `pi` 2→3 (the read-side store-mode warning
    added to `resolveConfig` — a behavioural edit to the shipped artifact, so an
    already-installed generation-2 copy must read as STALE rather than as
    `modified-artifact`, i.e. "local edit").  #3512 then moved `pi` 3→4 on a
    PROSE-ONLY edit (a stale sentence in the header about the agent-infra
    producer's egress gate), and the generation moves anyway: the detector's
    final test is `installed.read_bytes() != contract.source.read_bytes()`, so
    an installed generation-3 copy carrying the previous comment is accused of
    being a LOCAL EDIT it never made, while a bump makes it read as STALE and
    prompts a reinstall — the right advice whenever the shipped bytes move
    (`test_a_shipped_pi_seam_byte_change_moves_the_generation` pins that pair).
    #2100 then moved `pi` 4→5: the drain is bounded and yields instead of
    running its spool scan on the `session_start` tick Pi awaits, a 402 quota
    refusal becomes a NAMED per-box state (`capture: BLOCKED (n queued, 402
    quota)`) instead of a silent per-item backoff, and the extension prints a
    per-box health line.  A generation-4 install still carries the unbounded
    drain that filled the spool on agent-infra#2100, so it must read as STALE.
    #14350 (D1 of #14342) then moved `pi` 32→33: the seam takes the spool's
    drain CLAIM (one drainer per box, across both legs) and a
    `capture_capacity_saturated` refusal no longer charges the entry — it ends
    the pass and records `blocked`. A pre-#14350 install keeps draining
    concurrently with the Python leg and keeps charging the box's refusals to
    per-entry backoff, which is the 908-entry / attempts-10-17 shape the epic
    starts from, so it must read as STALE. The `tortoise-volunteer.ts` marker
    moves with it because `contract_version_for("pi")` grades the PAIR as one
    contract.
    Those
    numbers are a reviewed decision, not a detail, so they are pinned once and
    explicitly.

    `pi` (#4680) reaches the same table through the ARTIFACT half of the
    contract: it ships a TypeScript extension and has no `HarnessLayout` —
    the no-fake-layout ruling documented on
    ``hook_install.get_layout_optional`` — so it is pinned by
    ``contract_version_for``, the ONE accessor that answers for a shell-hook
    layout and a non-shell artifact alike.
    """
    shipped = hook_install.contract_version_for(harness)
    assert shipped == _EXPECTED_INSTALL_CONTRACT[harness], (
        f"{harness} ships contract generation {shipped}, expected "
        f"{_EXPECTED_INSTALL_CONTRACT[harness]} — if that bump was deliberate, "
        f"update _EXPECTED_INSTALL_CONTRACT; if not, this is the revert")
    if harness == "antigravity":
        scripts = hook_install.get_layout(harness).scripts
        assert {
            script.source.name: hashlib.sha256(script.source.read_bytes()).hexdigest()
            for script in scripts
        } == _ANTIGRAVITY_GENERATION_DIGESTS[shipped]


def _pi_seam_without_marker() -> str:
    """The shipped Pi seam with its contract marker stripped.

    Models the real pre-contract population #4680 was filed about: a
    functioning Tortoise seam that declares no generation.  The BODY is kept
    intact on purpose, because ownership is sniffed from it — a synthetic body
    without a Tortoise signature would model a FOREIGN file, not a
    pre-contract copy of ours.
    """
    return "\n".join(
        line for line in _PI_SRC.read_text(encoding="utf-8").splitlines()
        if not line.startswith("// tortoise-hook-version:")) + "\n"


def test_pi_seam_carries_exactly_one_canonical_marker():
    """The Pi seam declares the SAME contract vocabulary as its three shell
    siblings, so a stale installed copy is comparable rather than
    unmeasurable (#4680).

    Mutation: delete the marker line from
    ``tortoise/pi-hooks/tortoise-capture.ts`` — ``read_hook_version`` returns
    ``None``, ``contract_version_for('pi')`` returns ``None``, and both this
    test and the generation pin RED.

    ⚠️ The number here is the CURRENT generation and moves with every bump — as
    do ``_PINNED_PI_SEAM_INSTALL_CONTRACT`` and the tables below ("Edit the
    artifact, move the generation, update this pair — all three in one commit").
    What is never rewritten is a SHIPPED entry in ``_GENERATION_DIGESTS``.
    """
    assert hook_install.read_hook_version(_PI_SRC) == 52
    assert hook_install.count_canonical_markers(_PI_SRC) == 1, (
        "the Pi seam must carry exactly ONE column-0 marker (a second one is a "
        "site marker that would be mistaken for the contract)")


#: The ``(generation, sha256)`` pair the shipped Pi seam must carry.  They are
#: ONE unit: ``detect_artifact_install`` first compares the
#: ``tortoise-hook-version`` marker and, **when the markers MATCH**, the raw
#: bytes — so a byte change under an unchanged generation is a state the
#: classification cannot represent, and it degrades to ``modified-artifact``
#: ("local edit").  #3512 walked into exactly that with a comment-only header
#: edit at generation 3: no test watched, because every install test copies the
#: SHIPPED bytes and so compares equal by construction.  Edit the artifact, move
#: the generation, update this pair — all three in one commit.
#: Generation 16 (capture-loss, #10479): the seam stops EVICTING an undelivered
#: capture to make room (the prune candidate set is filed-entries-only), refuses
#: a growth that would push a legal stored entry past the per-entry bound instead
#: of marking it terminal, credits reclaimable orphan bytes in `spoolSaturated` so
#: the refusal cannot outlive the condition it measures, and reports a sixth
#: health state `capture: SATURATED` — the ceiling-filled-by-terminal-entries case
#: that used to read `capture: OK (0 queued)`, byte-identical to a healthy box.
#: Behaviour moved, so the generation moved with it: an installed generation-15
#: copy keeps the old evicting prune and would otherwise read as a local edit.
#: Generation 17 (capture-loss, #10479 review): the refusal-ledger dedupe became a
#: bounded map of `CAPTURE_REFUSAL_STAMP_MAX` (session, reason) pairs instead of a
#: single stamp — two concurrently-refused sessions used to overwrite each other
#: and re-amplify one ledger line per turn each — and its spool fingerprint became
#: the same STRING the Python leg writes (`<name-digest>:<mtime_ns>`; the previous
#: number could never equal Python's string, so neither leg suppressed a repeat
#: the other recorded). Behaviour moved, so the generation moved with it.
#: Generation 18 (capture-loss, #10479 review): the ADMISSION GUARD stopped
#: `JSON.parse`-ing every meta on every `turn_end`. It now answers a re-observed
#: refusal at an unchanged spool state, and a spool nowhere near a ceiling, from
#: one directory listing — measured 1.4 s per refused turn at 20 000 entries, the
#: ceiling this PR raises 20x. Behaviour moved (the guard's cost, and the two
#: fast paths' precondition checks), so the generation moved with it.
#: Generation 19 (#11662): #11636 changed this file's BYTES without moving the
#: generation, so every install made from generation 18's bytes read
#: `modified-artifact` — the verdict whose message is "you hand-edited this
#: file" — on the next `hooks status` / `doctor`. Only the header line and a
#: ledger paragraph change in this commit: the marker moves onto the bytes #11636
#: already landed, and nothing behaves differently — which is what turns that
#: accusation into the honest `stale-artifact`
#: ("reinstall"). Both halves of the Pi seam move together, because
#: `contract_version_for('pi')` grades them as ONE contract.
#: Generation 20 (#12379): the seam carries the Python drain's
#: `extraction_outcome: "unknown"` marker across its own re-snapshot, so the
#: trace survives past the session's next `turn_end` (BEHAVIOUR moved, so the
#: generation moved with it).
#: Generation 21 (#11802): the drain stops DESTROYING a spool entry it could not
#: read. Reading and parsing were ONE `catch`, so a `PermissionError` at `open`
#: was recorded as "meta is not valid JSON" — a claim about bytes the process
#: never opened — and the transcript was quarantined while the meta (the only
#: copy of the session id, the capture instant and the retry state) was unlinked.
#: 1,356 of 3,384 lost sessions were this class. A read refusal is now
#: `meta_unreadable`, RETAINED and retryable with both files left in place; only a
#: real parse failure keeps the quarantine path. Behaviour moved, so the
#: generation moves with it — a generation-20 install must read as STALE
#: ("reinstall"), never as `modified-artifact` ("local edit"). Both halves of the
#: Pi seam move together: `contract_version_for("pi")` grades them as ONE
#: contract, so `tortoise-volunteer.ts` carries the SAME number (its own digest
#: lives in `_READ_SEAM_GENERATION_DIGESTS`).
#:
#: Generation 22 (#12460): the FILING path reads the 2xx body, so the marker can
#: be stamped and — the half #12379 left as a residual — CLEARED when the body
#: settles the ending. BEHAVIOUR moved on shipped bytes: a
#: generation-21 copy installed from main still cannot clear, so it must read
#: STALE. ⚠️ 22, not 21: #12479 landed generation 21 on main first, and two byte
#: sets must never share one generation (every honest gen-21 install would read
#: `modified-artifact`, "local edit", against ours).
#:
#: Generation 23 (#12603): the REFUSAL path reads the session back. A retryable
#: refusal (or the `REQUEST_TIMEOUT_MS` abort behind the #12374 shape) is
#: followed by `GET /v1/sessions/<id>`, the served turns are matched against what
#: was just POSTed, and an explicit `extraction.outcome_known: false` stamps the
#: `extraction_outcome: "unknown"` marker — which had NO producer on this leg
#: before. BEHAVIOUR moved on shipped bytes: a generation-22 copy still cannot
#: stamp, so it must read as STALE ("reinstall"), never as the user's
#: `modified-artifact` ("local edit").
#: Generation 27 (#14347 review, cycle 3, finding F1): the writer refuses a
#: snapshot when the stored TURN LOG cannot be read, on the same rule the META
#: axis already had — the log axis was only consulted inside the unreadable-meta
#: arm, so a readable meta beside a mode-`000` log reached the atomic write and
#: REPLACED it (`written: true`, no record, no `.orphan`). BEHAVIOUR moved on
#: shipped bytes: a generation-26 copy still silently overwrites a turn log it
#: could not read, so it must read STALE ("reinstall"), never
#: `modified-artifact` ("local edit"). The READ half moves its header only (its
#: behaviour is untouched) because `contract_version_for('pi')` grades the pair
#: as ONE contract.
#: ⛔ GENERATION 34 IS THIS PR'S (#14480); GENERATION 33 SHIPPED ON `main` IN #14423.
#: The doctrine above is why: once a generation is on `main`, installed copies carry
#: its marker, so a byte change under the SAME number makes `detect_artifact_install`
#: grade every one of them `modified-artifact` — a BLOCKING "local edit" (see the
#: block above `_PINNED_PI_SEAM_INSTALL_CONTRACT`). Earlier heads of this PR re-cut
#: generation 33 in place on the false premise that it had never shipped; the entry
#: for 33 below is now `main`'s frozen digest and 34 carries this branch's bytes.
#: ⚠️ HOW MANY TIMES THIS FILE'S BYTES MOVED — MEASURED, not estimated, because THIS note
#: is what a later re-pinner reads before judging whether reusing a number is safe:
#: `for c in $(git rev-list --reverse <base>..HEAD); do git show "$c:tortoise/pi-hooks/tortoise-capture.ts" | sha256sum; done | sort -u | wc -l`
#: returns **22 distinct forms over 57 commits** for the range `6a72cfd661..1474ec7bf58d`
#: (`git rev-list --count 6a72cfd661..1474ec7bf58d`), including `main`'s shipped form at
#: generation 33 and that head's at generation 34. ⛔ `6a72cfd661` is NOT the merge base —
#: `git merge-base origin/main HEAD` is one commit later (`2f380536`), and the two ranges give
#: different counts (21 forms over 56 commits), so the range is spelled out rather than
#: described, and both figures are quoted AT A HEAD (`1474ec7b`), never against `..HEAD`.
#: ⛔ THE NUMBER IS RE-DERIVED, NEVER CARRIED. An earlier version of this note claimed
#: "ELEVEN re-cuts / TWELVE distinct forms / this branch's 25 commits" and listed eleven
#: digests, NONE of which occurs in that range at all — a figure nobody could reproduce
#: with the command printed beside it (review at `bcb52e1d`, P3). The command stands
#: here so the next reader can check it in one line, and the form is `sort -u`'s.
#: The re-cuts are BEHAVIOUR as well as comments, and the digest covers both because it
#: is the `sha256` of the whole file (graded at
#: `test_a_shipped_pi_seam_byte_change_moves_the_generation`):
#:   * `c214f341` — the two legs' clock units unified (`CLAIM_VERSION` 1 → 2);
#:   * `e3577f40` — a claim we cannot READ is honoured, never deleted;
#:   * `7ed7ca32` — reads `lstat`-gated (the FIFO hang) and the lease format guarded;
#:   * `9bc74585` — `release` reads the token BEFORE moving anything;
#:   * `9550ea60` — `clearUnusableClaimPath` discriminates `isDirectory()` (a FIFO
#:     could never be removed: a permanent drain block) and the release order is
#:     graded on the CALL;
#:   * this head — the release-ordering test seam, and the Pi leg's symlink case.
#: ⛔ Reusing an unreleased generation for a behaviour fix is the same exception, not
#: a licence, and it does NOT generalise: from the moment 33 reaches `main` the
#: entries are FROZEN and the next byte change needs a NEW generation. The READ half
#: is untouched throughout (`904d2742…`), exactly as generation 31's re-cut did.
#: ⚠️ …and the list above STOPS at `9bc74585`, because the next byte change was not a
#: commit on either side: it was the MERGE of the two lanes' cycles. ⛔ A MERGE IS A
#: BYTE SET NEITHER PARENT HASHED, so no row above describes the bytes this pin names
#: — the digest is re-derived from the merged tree on every merge
#: (`sha256sum tortoise/pi-hooks/tortoise-capture.ts`), never carried over from
#: either side. A pin that survives a merge unexamined is a pin nobody derived.
#: ⚠️ …and a FIFTH at the cycle-7 review's own fix: the Pi leg gained the cause
#: `acquireDrainClaim` could not previously NAME (an UNCLEARABLE obstruction at the
#: claim path is not a holder — it reports `state.obstruction`, the caller runs the
#: pass UNCLAIMED and prints the reason, where it used to report a phantom
#: `heldByClaim` for every pass, forever), plus the `takedown` seam `renew`'s CAS
#: test drives. Both move BEHAVIOUR on shipped bytes, so the digest moved with them
#: — derived from this tree, never carried.
#: ⚠️ …and a SIXTH, still the review's: the exclusion being OFF became a DURABLE
#: fact on this leg (`CaptureStatus.claim_unavailable` + the health-line term, the
#: Python twin's exact words) and the failed restore of a displaced claim now WARNS
#: instead of vanishing. Both are BEHAVIOUR on shipped bytes.
#: ⚠️ …and a SEVENTH, from the review of THAT head, and it is the one that shows why
#: this list is not bookkeeping: the obstruction clear learned to tell `GONE` from
#: `REFUSED`. It answered a BOOLEAN, so a peer that removed the obstruction first (the
#: COMMON case — the `ENOENT` of a peer's own unlink) came back as "cannot be cleared"
#: and the caller ran the WHOLE PASS unclaimed beside a live peer claim: the
#: two-drainer defect this generation exists to remove, reproduced from the one path
#: that was meant to be the safety valve. The removal also became identity-checked
#: (`lstat` → `unlink` was the protocol's only uncompared delete, and it could take a
#: claim installed under it). Both are BEHAVIOUR, and both move bytes on THIS file
#: because the Pi leg carries its own copy of the same fix.
#: ⚠️ …and an EIGHTH, from the review of THAT head (#14480): the identity-checked
#: removal was REPLACED rather than narrowed — the object at the claim path is now
#: MOVED ASIDE (`rename`) and the object that LANDED is what gets judged, because
#: `unlink` is by NAME and an inode compare is not evidence (a freed inode number is
#: reused, so "same dev+ino" can be a different live lockfile). A peer claim that
#: lands in the window is put BACK and reported as CONTENTION rather than as an
#: unclearable path, and the health line's durable claim term now reaches EVERY
#: verdict (BLOCKED / SATURATED / INACTIVE / UNREADABLE), not only the last one.
#: Behaviour on shipped bytes, so the digest moves again — derived from this tree,
#: never carried.
#: ⚠️ …and a NINTH, still #14480's own review (F1): the durable claim fact could be
#: ERASED by a pass that never asked for the claim. The targeted (live) pass takes no
#: claim by design and wrote a fresh `ok` record carrying no claim field, so one
#: SessionEnd erased the warning — on the SHARED `status.json`, meaning this leg
#: silenced the Python leg's reader too. The clearing/carrying rule is now ONE
#: exported function (`applyClaimPolicy`) rather than a property of four write sites,
#: and it carries the fact forward on every write that did not hold the claim.
#: ⛔ GENERATION 34, NOT A RE-CUT OF 33 (#14480 cycle-20 review, P1). Every earlier
#: re-cut of this tuple argued "33 has never shipped" — that was FALSE. Generation 33
#: SHIPPED on `main` in #14423 (`da82ece4226`: marker 33, capture digest
#: `746075470aab…`), and `main`'s own entry below records exactly that. Re-cutting 33
#: in place would keep the marker at 33 while the bytes moved, and
#: `hook_install.detect_artifact_install` grades an installed artifact whose marker
#: MATCHES but whose bytes DIFFER as `modified-artifact` — a BLOCKING finding
#: (`tortoise/hook_install.py`, the arm beside `ahead-artifact`, which is the one that
#: passes `blocking=False`). So every Pi install made from `main` would read as a
#: local edit after this merged. A byte change at a shipped generation therefore moves
#: the generation, which is what this file's own doctrine says one line below.
_PINNED_PI_SEAM_INSTALL_CONTRACT = (
    52,
    "0b0dcc6723f016775580e533ffb7dc2847e7e913c977cc80afb137b77fb382c5",
)

#: One digest per generation from generation 3 forward, so "bytes changed,
#: generation left alone" cannot be certified by editing the pair above by itself:
#: a pair is self-consistent whatever bytes it names, and the shape #3512 shipped
#: (a comment-only header edit at generation 3) is exactly the one that must be
#: seen.  A new byte set therefore needs a NEW generation and a NEW entry here;
#: an existing entry is never rewritten.
_GENERATION_DIGESTS = {
    # Generation 22 (#12460): the filing path reads the 2xx BODY, so the Pi leg
    # can stamp and CLEAR the unrecorded-outcome marker the Python drain writes
    # into the same spool meta. BEHAVIOUR MOVED on shipped bytes: a
    # generation-21 copy installed from main still cannot clear the marker (a
    # session the server resolved keeps reading as "no recorded outcome at the
    # time" on `session health`), so it must read STALE; a byte change under an
    # unchanged generation would instead read as the user's `modified-artifact`.
    # ⚠️ 22, not 21, because #12479 landed generation 21 on main first.
    22: "4a81ae76e670b4918b2e54b25b3634d966b0fec86adde94e261951000ceaf2b1",
    # Generation 24 (#13039): a MARKER-ONLY edit on this artifact. The behaviour
    # change is in the READ half — the per-turn seam now CARRIES the served
    # reflex's `degraded_reason` (a 200 with an empty block + `timeout` used to be
    # indistinguishable from "the graph holds nothing relevant"), discloses it to
    # the model, and reports a `volunteer:` health line — but
    # `contract_version_for("pi")` grades the PAIR as one contract and answers
    # None when the two markers disagree, so this half carries the same number.
    # A new byte set still needs a NEW entry (the sha256 moves on a comment).
    24: "8e736a10aec5fea9665138de9b17313efaea0d32aea28c7445d97a85b6cc241e",
    # Generation 23 (#12603): the PI leg can STAMP the marker it could only ever
    # CLEAR. The confirm-on-refusal read (`GET /v1/sessions/<id>` + a turn match
    # + an explicit `extraction.outcome_known: false`) is the stamp's first live
    # input on this leg — before it, `session health` on a Pi box reported nothing
    # for a session the server never recorded an extraction outcome for, which is
    # the silence #12379 exists to end. Behaviour moved, so the generation moved
    # with it.
    23: "293d2e2f5c892910d844d6767456367a4e65923470d32a046dd01453e2519ba5",
    # #11802: the drain stops destroying an unreadable spool entry. Both Pi
    # halves move together (one contract), so the READ seam gains its own 21
    # entry below.
    21: "bec220fc1acac6d886c7e13d221130c1fc5918750b171bb59e3369ff1f31b1d5",
    # #14342 D2 (#12483/#12484/#12487): the spool cannot lie — a
    # retained-unreadable entry is COUNTED by both ceilings, undecodable meta
    # bytes are a read-class refusal instead of a destroy, and the writer never
    # overwrites bytes it could not use as a prior. Behavioural, so the
    # generation moves. The READ half moves its header only (its behaviour is
    # untouched) because `contract_version_for('pi')` grades the pair as ONE
    # contract and answers None when the two markers disagree.
    25: "5e6821d800ff8b5a5e7079bb1ec21fc0be9ce60029f6d965ac536f86b26c6f9d",
    # Generation 26 (#14347 review, cycle 2): five defects at the seams the
    # THREE-STATE prior read opens — the quarantine gate follows BYTES on disk
    # instead of the parsed-turn COUNT (a byte-bearing log that parses to zero
    # turns was overwritten, #12487's own signature); the admission probe scans
    # with `repair: false` so a REFUSED write still mutates nothing; the bytes a
    # resync is about to quarantine enter the projection (`pendingOrphanBytes`)
    # so an admitted resync cannot then evict the orphan it just preserved; the
    # COUNT ceiling counts the unreadable and corrupt classes (`unreadableCount`)
    # so writer and health line stop disagreeing about one directory; and
    # `quarantineLog` returns its target on SUCCESS, so an admitted resync no
    # longer records "QUARANTINED to (none)". BEHAVIOUR moved on shipped bytes,
    # so the generation moves with it — a generation-25 copy still overwrites a
    # zero-turn log and still repairs inside a refusal, and must read STALE
    # ("reinstall"), never `modified-artifact` ("local edit"). The READ half moves
    # its header only (its behaviour is untouched) because
    # `contract_version_for('pi')` grades the pair as ONE contract.
    26: "1f00f887bf6357fad31f0673e45e59339810e52d859dfcf24934a1a6451e012b",
    # Generation 27 (#14347 review, cycle 3, finding F1): the LOG axis of the
    # three-state prior read is enforced on its own, not only inside the
    # unreadable-META arm. A readable meta beside an unreadable turn log used to
    # reach the atomic write (a rename needs no READ permission on the target),
    # so the stored turns were replaced with `written: true` and no record. The
    # 26 entry stays exactly as it shipped.
    27: "bbf96453ebca3d1ef0fc0ea49df301938f5ac47a0bf9ce5641c00ad6aa28313a",
    # Generation 28 (#14347 review, cycle 3, the other three findings, on top of
    # gen 27): `prune_spool`'s eviction loop ignored the byte floor its own guard
    # computes, so a spool over BOTH ceilings spent every filed entry to relieve
    # ONE count slot (measured: 5 filed 100-byte entries + one 2,000-byte
    # undelivered entry at maxEntries=3 lost all 5 and stayed over the byte
    # ceiling); the unusable-prior record was emitted BEFORE the admission
    # decision and shared one stamp across two dispositions, so a refused write's
    # ledger claimed an append it never made and a later diverge had its
    # QUARANTINE record suppressed; and `entryOnDisk` asked whether the META was
    # present, so a byte-bearing `.turns.jsonl` with no meta (this writer stores
    # the log FIRST, so an ENOSPC leaves exactly that) was overwritten with no
    # record, no `.orphan` and no accounting on either ceiling. BEHAVIOUR moved
    # on shipped bytes, so the generation moves with it — a generation-27 copy
    # still spends the filed class and still overwrites a meta-less log, and must
    # read STALE ("reinstall"), never `modified-artifact` ("local edit"). The 27
    # entry above records the byte set gen 27 was cut from; neither 27 nor 28 has
    # SHIPPED, and a new byte set always gets a NEW entry rather than a rewrite.
    28: "75854cc98cdaa865d66be81ba241c77009b40044c38f44d2d49e389a6bc10022",
    # Generation 29 (#14347 review, cycle 4, P1): the admission fast path's COUNT
    # term could not see the class cycle 3 introduced. `_scan_spool` counts a
    # byte-bearing `.turns.jsonl` with no meta (`scanSpool`'s third element), so
    # a lone log IS in `parsedCount` — but `cheapSpoolScan` read the count from
    # `*.meta.json` NAMES only, so its own docstring's guarantee ("both numbers
    # here are UPPER bounds … 'under both ceilings here' is a proof of 'not
    # saturated there'") was false for the count term. Measured: one meta-less
    # log with `maxEntries: 1` gave `spoolSaturated === true` and health
    # `saturated`, while `writeSpoolEntry` returned `written: true` with
    # `discards: []`. That is the ENOSPC shape this PR is about (the writer
    # stores the log BEFORE the meta). The fast path now returns `undefined` for
    # such a directory, falling through to the full scan. BEHAVIOUR moved on
    # shipped bytes, so a generation-28 copy — which still admits that write —
    # must read STALE ("reinstall"), never `modified-artifact` ("local edit").
    # Neither 28 nor 29 has SHIPPED, and a new byte set always gets a NEW entry
    # rather than a rewrite.
    29: "669165f0d337c419174a35db24b4a2ba984a31965a4694057eeef7de54860b4d",
    # Generation 30 (#14347 review, cycle 5 — two independent lanes, merged).
    # (a) Cycle 4 made the fast exit DECLINE the whole directory as soon as one
    # meta-less turn log existed. That closed the under-count, but nothing reaps
    # a meta-less log — `prune_spool` reaps metas and `.orphan` only — so one
    # abandoned session left every later turn paying the full parse: measured
    # 137.7 ms -> 690.5 ms per `_admission_saturated` on a 5 000-entry spool. The
    # count is now EXACT instead: `names` (meta names, which covers
    # parsed+unreadable+corrupt exactly) plus the BYTE-BEARING meta-less logs,
    # minus the zero-byte ones the real count also skips — so the fast path stays
    # ON and cannot under-count.
    # (b) The COUNT term named two different populations in two places. The
    # writer's `addsEntry` operand was `prior === undefined`, written when
    # `parsedCount` was `metas.length` alone; `parsedCount` later became
    # `metas.length + unreadableCount`, so an unreadable entry was counted twice
    # and its own growth was refused PERMANENTLY (the refusal stamp replays and
    # the projection only grows) on a spool the health line called relievable.
    # `pruneSpool`'s `count` was still `metas.length` while the ceiling was set
    # from `parsedCount`, so with K retained-unreadable entries the spool settled
    # at `maxEntries + K`. All three are behaviour changes on shipped bytes, so a
    # generation-29 copy must read STALE ("reinstall"), never `modified-artifact`
    # ("local edit"). Neither 29 nor 30 has SHIPPED, and a new byte set always
    # gets a NEW entry rather than a rewrite.
    30: "06afdd39f5f1e13c45799bc4d9ba4a22607cf001f1b6aa8aa6a8be2b5637cddf",
    # Generation 31 (#14347 review, cycle 6, findings 1+2+3). (1) The STRICT
    # arm's floor carried no `+1`, so `capture_health_line` — the primary caller
    # of that arm — answered "would a NEW capture be refused?" as if the capture
    # added nothing: three readable undelivered + one FILED at `max_entries=3`
    # reported `DRAINING (3 queued)` while the writer refused every new capture.
    # That is a false PASS, the #2100 class the predicate exists to prevent.
    # (2) `prune_spool` counted stems its own repairing scan had just unlinked
    # (corrupt metas), so it evicted one filed entry per corrupt meta for a
    # count overage that had ceased to exist inside the same call. (3) The
    # over-bound refusal described an ABSENT meta as one that "cannot be read",
    # which `prior_desc` exists to prevent. BEHAVIOUR moved on shipped bytes for
    # (1) and (2), so a generation-30 copy must read STALE ("reinstall"), never
    # `modified-artifact` ("local edit"). ⚠️ This file's never-rewrite rule
    # protects a SHIPPED digest and this file records the exception (generation
    # 6): a NEVER-SHIPPED generation may be re-cut. Neither 29, 30 nor 31 has
    # shipped, and each entry below records the byte set its own commit carried.
    # ⚠️ 31 was re-cut once (#14347 review, cycle 7, finding 1): the Pi leg's
    # `addsEntry` COMMENT still stated the operand cycle 5 removed ("an unreadable
    # meta … still ADDS one to the count") twelve lines above the block that says
    # the opposite, so the Python twin's wording was copied across. Comment-only,
    # no behaviour change — but a comment IS bytes here, so the generation-31
    # digest moved with it (the same never-shipped re-cut that 29 and 30 carry).
    31: "461c210f8daf22f170dabe3989985d41d594f8908eb398e7c143d8720dcc79db",
    # Generation 32 (#14347 review, cycle 11, findings 1+2). (1) `spoolSaturated`
    # counted the corrupt stems its own repairing scan had just unlinked, so the
    # predicate answered SATURATED for a spool its repair left able to admit a
    # capture — and answered the opposite one call later; `pruneSpool` excluded
    # those stems since cycle 6, so both readers of the third element now share
    # ONE definition (`liveUnreadableStems`). (2) An unusable meta with NO stored
    # turn log fell through both record arms, so the write dropped the entry's
    # filing state with no ledger line; it now carries its own
    # `unusable-meta-fresh:` stamp. BEHAVIOUR moved on shipped bytes, so a
    # generation-31 copy must read STALE ("reinstall"), never
    # `modified-artifact` ("local edit").
    32: "3660e09dd73a13251c9cb87587ba7e4d00c52503a50aa6e22c1424154009779c",
    # Generation 33 (#14350, D1 of #14342): BEHAVIOUR MOVED on shipped bytes —
    # the drain takes the spool's cross-process CLAIM (one drainer per box,
    # across both legs), a `capture_capacity_saturated` refusal no longer charges
    # the entry's `attempts` but ends the pass and records `blocked`, and a
    # capacity refusal is now named on the health line. A generation-32 install
    # keeps draining concurrently with the Python leg and keeps charging the
    # box's refusals to per-entry exponential backoff — the 908-entry /
    # attempts-10-17 shape #14342 starts from — so it must read STALE.
    # ⛔ RE-CUT IN PLACE, before it shipped: this same unmerged generation gained the
    # cycle-6 review's two Pi-leg fixes — `clearUnusableClaimPath` now discriminates
    # on `isDirectory()` (`rmdirSync` raised `ENOTDIR` on a FIFO/socket, so the arm
    # that was supposed to clear corruption answered `false` and the object could
    # never be removed: a permanent drain block), and `release()` reads our token
    # before it moves anything. ⛔ THIS REASON NO LONGER APPLIES TO 33: generation 33
    # DID reach `main` (in #14423), so the "no installed copy carries it" premise that
    # justified these in-place rewrites was FALSE — which is why this PR now ships
    # generation 34 and 33's entry is frozen at `main`'s digest (#14480 cycle-20
    # review, P1). The rewrites themselves are the record of what 33's bytes became
    # before it shipped.
    # ⛔ AND ONE MORE, from the cycle-7 review: `acquireDrainClaim` gained an
    # injectable `takedown` seam so THIS leg's release ORDER can be graded on the
    # CALL, as the Python twin grades it by monkeypatching `_takedown`. The
    # byte-indistinguishability that made the first attempt vacuous (rename + link
    # preserves inode, mtime and content) is why the order has to be observed at the
    # call site rather than at the filesystem.
    # ⛔ AND THE MERGE-GATE REVIEW'S RUNTIME FINDING: `reclaim` — the compare-and-swap
    # that re-arms a lease which lapsed during the pass's own unbounded whole-spool
    # scan, on both legs. A behaviour change on shipped bytes, and the digest moves
    # with it; ⛔ and 33 DID reach `main` (in #14423), so the "still has never shipped"
    # claim this line used to make was false — the branch now ships generation 34.
    # ⛔ AND TWO MORE, from this PR's LAST review (#14480, P1 and P2), both BEHAVIOUR
    # on shipped bytes:
    #   * `readCaptureStatus` gates on `lstatSync(...).isFile()` before it reads, so a
    #     FIFO at `status.json` no longer blocks `open(2)` FOREVER — and it did so
    #     INSIDE the claimed section, so the spool stayed claimed until its lease was
    #     judged stale. The Python twin carries the same gate.
    #   * the operator line gained a SECOND claim-axis term (`drain claim UNREADABLE`)
    #     for the one arm that blocks permanently, and the two legs now render every
    #     claim reason identically for non-string values.
    # ⛔ AND THIS DIGEST IS DERIVED FROM THE MERGED TREE, never from either side: this
    # lane re-cut it to `49a2c0a8…` on its own, and two peer lanes re-cut it to
    # `6652dd6b…` and then `b775fcab…` on theirs — a merge is a byte set NEITHER
    # side hashed, so every one of those is wrong here and only the merged tree's
    # digest is right.
    33: "746075470aab91f1cbf96b117183a713988bac92745e074a27077bb27a2a00aa",
    # Generation 34 (#14480): the D1 follow-up. The drain's exclusion became a durable
    # fact, the obstruction clear stopped running passes unclaimed, and the Pi leg's
    # disposal/claim-policy arms were brought into line with the Python twin. A NEW
    # generation rather than a re-cut of 33 because 33 SHIPPED — see the block above
    # `_PINNED_PI_SEAM_INSTALL_CONTRACT`. The entry above is `main`'s, frozen.
    34: "90af077eb5a0dad59c789c8e1acd8b987168f23932d754132e0638d0e57b0f22",
    # Generation 35 (#15002): the two defects the owner read off his own pane.
    # (1) the extension's status/diagnostic lines route to `ctx.ui.setStatus` plus
    # `<spool-parent>/capture-status.log` instead of `console.log` — which nothing
    # redirects in an interactive session (`takeOverStdout()` runs only when
    # `appMode != "interactive"`), so those lines landed on the terminal the TUI
    # was drawing on and interleaved with the editor the owner was typing into;
    # (2) the store-sync
    # sweep RESOLVES the CLI through the chain the shell hooks use instead of a bare
    # `spawn("tortoise")`, so a box whose CLI is only `python -m tortoise` stops
    # recording `cli_missing` forever. Behaviour moved on shipped bytes and 34 has
    # SHIPPED, so a generation-34 copy must read STALE ("reinstall"), never
    # `modified-artifact` ("local edit").
    # Re-cut IN PLACE — while 35 was UNSHIPPED. At the time, `origin/main` carried
    # marker 34 and digest 90af077e…, so no install made from main could be carrying
    # "marker 35, different bytes" and no `modified-artifact` grading could be tripped
    # by re-cutting it. ⛔ THAT WINDOW IS CLOSED: 35 SHIPPED on main with #15026
    # (`dea739e1ec`, digest cc698302…), so the entry below is FROZEN and re-cutting it
    # now grades every install made from main as a blocking `modified-artifact` —
    # a "local edit" the operator never made. A further byte edit MOVES the
    # generation (that is what 36 is). A copy installed from an earlier head of this
    # branch (`c623458ade`, capture digest b4854c9f…) reads `modified-artifact` while
    # 35 is current and `stale-artifact` now that 36 is — either way it is
    # reinstalled, which is this file's grading doing its job, not a defect. The byte change is
    # the #15026 review's comment corrections — the inverted `takeOverStdout` causal
    # claim (it runs only when `appMode != "interactive"`, so an interactive session
    # is polluted because NOTHING redirects `console.log`), the `hook-src-dir`
    # record's real owner (a shell-hook install; a Pi install writes none, #4680), and
    # the sweep's "nothing resolved" warning now naming `$TORTOISE_SRC_DIR`, the one
    # route a Pi-only box can act on. Behaviour otherwise untouched. 35 has since
    # SHIPPED, so its entry is frozen and this narrative is history.
    #
    # SECOND re-cut of the same generation (same #15026 review, after the three
    # corrections above): the byte change is the `_liveSweepChildren` tracker plus
    # `_drainRealSweep`, a TEST seam on the same footing as `_resetStatusRouting` —
    # without it a row's real sweep child emits its `close` warning on a later tick
    # and the warning lands in the NEXT row's footer (measured: `store-sync sweep
    # exited 0 but wrote no fresh status` overwriting a held-back line, order- and
    # timing-dependent, ~2 failures in 3 full runs). No capture behaviour changes.
    #
    # THIRD re-cut (same #15026 review): the resolver regressed WINDOWS. `_which`
    # required a POSIX exec bit and probed the bare name, but libuv reports
    # 0o666/0o444 for a runnable `tortoise.exe` and `pip` installs the console
    # script WITH the extension — so every rung failed on win32 and the backstop
    # recorded `cli_missing` forever, the #15002 symptom the fix exists to remove.
    # The old `spawn("tortoise")` let libuv resolve through PATHEXT, so this was a
    # REGRESSION, not a pre-existing gap. The platform now decides what a console
    # script is (`_cliNames`, `.venv/Scripts/`, existence instead of an exec bit),
    # with `platform`/`delimiter` seams so the Windows shape is testable on POSIX.
    # 35 was UNSHIPPED at the time, so that was a re-cut and not a bump — 35 has
    # since SHIPPED (#15026, dea739e1ec), so the entry is frozen (see the note beside
    # the `35:` digest below).
    #
    # FOURTH re-cut (same #15026 review, on the win32 fix itself): probing `.cmd`/
    # `.bat` while spawning them DIRECTLY is not a fix — Node's `process_wrap.cc`
    # returns `UV_EINVAL` for an `IsWindowsBatchFile` target, so a `tortoise.cmd`
    # would be found, refused, and recorded `cli_unrunnable` (inert, and worse than
    # not finding it). The batch names are now a SECOND rung, run through `ComSpec`
    # (`/d /s /c`), and the `;` PATH split plus the "bare name is still a candidate"
    # arm are pinned by the same row.
    #
    # FIFTH re-cut (same #15026 review, merged with the win32 work): a `tortoise`
    # DIRECTORY earlier on PATH satisfies an exec-bit test, and `_which` returned
    # the first match — so the resolver pinned rung 2 to something `execvp` cannot
    # start and a working CLI further along PATH was never reached: the backstop
    # inert on a box that HAS the CLI. `_defaultExecutable` now requires a regular
    # file on every platform; the win32 arm is unaffected (no exec bit there).
    #
    # SIXTH re-cut (last of this review): rung 1 (`$TORTOISE_CLI`) was the one rung
    # NOT run through `_wrapBatch`, so a Windows operator pointing it at their `npm`
    # `.cmd` got the file resolved and then refused by `spawn` (`UV_EINVAL`) —
    # `cli_unrunnable`, backstop inert, for the file the PATH rung handles. And
    # `ComSpec: ""` defeated the fallback via `??` (`spawn("")` → ENOENT), so the
    # hard-coded default was unreachable in exactly the case it exists for.
    #
    # SEVENTH re-cut (#15026 review finding 1, P1): `/s` was combined with NODE's
    # automatic argv quoting, and `cmd /?` rule 2 (which `/S` forces) strips the
    # leading quote plus the LAST quote on the line — so a shim path containing a
    # space had its quotes eaten, the child failed to start, and the Windows backstop
    # went inert: the #15002 symptom, on the platform the rung exists for. The spawn
    # now builds ONE pre-quoted command line and passes
    # `windowsVerbatimArguments: true`, so the pair `/s` strips is the one this seam
    # added (the `cross-spawn` shape). The same byte set also stops `_wrapBatch`
    # reading `process.env.ComSpec` a second time — the resolver is a seam and must
    # see only the `env` it was handed, which is what made one suite row green on
    # POSIX and red on every Windows host. Generation 35 was UNSHIPPED at the time
    # (main's marker was then 34), so that in-place re-cut was legitimate under the
    # entry's own rule — ⛔ 35 has since SHIPPED on main (#15026, dea739e1ec, digest
    # cc698302…), so its entry is FROZEN and a further byte edit MOVES the generation
    # (that is what 36 is).
    # Re-cut again here (#15026): `sweepSpawnArgs` returned `tail` for a NON-batch
    # CLI, which silently dropped the module rung's `-m tortoise` prefix — spawning
    # `python store-sync …`, inert forever on the checkout-only box #15002 was filed
    # about. Fixed and pinned by a MODULE-rung row (the end-to-end row cannot see it:
    # a console script's prefix is empty).
    # Re-cut again (#15026): `_cmdQuote` "escaped" `"` with a backslash, which cmd
    # does not honour — it toggles on `"`, so a quote-bearing token ended the quoted
    # run and every following `&`/`|` became a command separator (an injection inside
    # the owner's process). A quoted cmd token CANNOT carry a `"` at all, so the seam
    # now refuses such a token (`unsafe_batch_arg`, no spawn) instead of building a
    # line whose parse differs from its intent. And rung 2 now scans DIRECTORY-major
    # like `cmd.exe`/libuv: previously a stale `Python\Scripts\tortoise.exe` later on
    # PATH could beat a fresh `%APPDATA%\npm\tortoise.cmd` earlier on it.
    # Re-cut once more to the review's last point: `sweepSpawnArgs` now returns
    # `null` (not `[]`) when a batch token cannot be represented, so the caller can
    # tell REFUSED from "nothing to run" and cannot spawn a bare `cmd.exe`; a new
    # end-to-end row drives the refusal and asserts the recorded reason, that nothing
    # was spawned, and that the spool queue is untouched.
    # Re-cut to the review's last point: an EMPTY token is unrepresentable too (it joins
    # to nothing, so `--cursor-dir` would swallow the following flag) and is refused —
    # a shorter line than intended is still a different parse.
    # ⚠️ Generation 35 SHIPPED on `main` (#15026, commit dea739e1ec). Its bytes are
    # frozen here at what main actually carries, and the follow-up moves to 36: a byte
    # change under the SAME number makes `detect_artifact_install` grade every install
    # made from main as `modified-artifact` — a BLOCKING "local edit" the operator never
    # made. (Every in-place re-cut of 35 before the merge was legitimate precisely
    # because 35 was unshipped then; that window closed when the PR merged.)
    35: "cc698302953b1c290ba53964c1f2d0b74d2e99e5e6d325f75791c0aaca461d84",
    # Generation 36 (#15026 follow-up): the `text === _lastShownText` dedupe arm of
    # `reportStatus()` returned WITHOUT disarming the held-back line, so a re-produced
    # footer line left an older pending text whose timer then fired on top of the newer
    # one — the footer settling on a superseded verdict while the durable record read
    # `A, B, A`. Cleared there now, and the row that covered the sequence (which asserted
    # the INVERTED expectation) is corrected. The read half moves with it (marker only).
    # Re-cut IN PLACE (36 has NOT shipped), and the byte change is the `reportStatus()`
    # docstring: it still promised that a held-back line is "pending, not lost — shown
    # when the interval elapses", which this change makes false. A held line is pending
    # in the DURABLE record, but it reaches the footer only unless a later production
    # made it stale (the re-produced-shown-text supersession above, or a newer shown
    # line). Comment-only on the behaviour; the bytes still move, so the digest does.
    36: "346905d89f90d165bcb23f82ef01cf71c5898256032e357f923154dec4ff3d9a",
    # Generation 37 (#14965): the READ half's bytes moved (the #14509 budget carry), so
    # the pair moves with it — marker-only on THIS half. `contract_version_for('pi')`
    # grades the PAIR as one contract and answers None when the two markers disagree.
    37: "bada8ec3a7ac46d0161821d48a0e3a024c3306d3cd6568d2726e4d62c9e68321",
    # Generation 38 (#15816): Pi read seam reads ~/.tortoise/settings.json +
    # restrict-only repo .tortoise-settings.json + vault-first credentials.json
    # + intent="auto" + visibility="marker" display; capture seam bumps in lockstep.
    38: "d5cb03bee06f675cadd8d992da2c594e5ab7664e7710b8a69af445ea473d4ca7",
    # Generation 39 (#15973, `294aad4`): main's shipped bytes — the marker moved
    # with the continuity-harness rollout, and this entry freezes that byte set
    # so the v40 bump below cannot be confused with a re-cut of 39.
    39: "5ac4cc54817ab315dd0572907a0847ead0780ed025946eff4fb1a37239731d16",
    # Generation 40 (#14374): the capture spool writer links the old turn log
    # into an orphan slot BEFORE the atomic replace, so the log is never absent
    # (#14359/#14374), and the prune + saturation predicate share one per-session
    # keep witness. Behaviour moved on shipped bytes; the READ half carries the
    # same generation number.
    40: "0ea9aa3d4bd4877a13f86efde09244b75f938a4d0177a18c0ba3f6d5a3e5bbeb",
    # Generation 41 (#14359 shape 2): a meta whose file stem disagrees with its
    # own `session_id` is a corrupt/unusable entry — counted through the
    # unreadable class against both ceilings and repaired by the drain scan —
    # never a duplicate entry for that session. Behaviour moved on shipped
    # bytes; the READ half carries the same generation number.
    41: "e803e7e7e11eae90ce291f5cc3f96560e212ecc013e8fd1d1e4b58bc91432cb3",
    # Generation 42 (#16006): preserve optional source-identity keys across the Pi
    # spool wire format, reject whitespace/non-string identities non-destructively
    # with existing entry bytes and bounded refusal records, and keep standing
    # `capture_recording_disabled` above transient quota/capacity refusals.
    42: "08c8fa6b6870c8357669d85c6c936787ca8b86fb3cd36065e279626120dbe2b4",
    # Generation 43 (#16627 / #16006): turn-log digest integrity guard, Phase 1
    # pending_digest replacement invalidation, origin_sensitive GET suppression,
    # and orthogonal policy_stop (409) vs version-pinned rejected_failure (422).
    43: "fb9b98f05aaabf556de4627202d29873df8ae68d04c7021d5ee9fc940b43df50",
    # Generation 44 (#16627 follow-up): torn-log repair keeps the delivered filed
    # marker/stamp (while a complete divergent log still refuses the carry).
    # Generation 43 SHIPPED on main in #17017, so its entry is frozen and this
    # byte set takes a NEW generation.
    44: "8f310333dfbe52fa1c90ecd00c20dec88d9119aa9bf63dd4bb6b092378ae7ec0",
    # Generation 45 (#17320): secret-less .tortoise.json routing on capture
    # (write_graph:null skip, destination headers/frozen spool destination).
    45: "50039dfe222c8ce8ed63a1e927e9f4a14c7b9b7411807a269f54f847f2a81685",
    # Generation 46 (#15030): interactive Pi volunteer status routing via
    # ctx.ui.setStatus + volunteer-status.log (0o600); marker parity on capture.
    46: "e529c7c6c074a2ae90810114f984c3a096c9864c7f7ab883bd8a886016e84dea",
    # Generation 47 (#17470): Pi backlog handoff and confirmation.
    47: "f5faaacf554329a635563f3ca0f7045d33a239d90d5a3a0c917a95e123c7b1ec",
    # Generation 48 (#11674): Backlog modes from #17698.
    48: "03f0077bd2956aace5a2ecd0802574d3b60bcb3cafbb7f212b6706dedba9e9ea",
    # Generation 49 (#14245): preserve credit and deferred retries in the backlog.
    49: "f3bf85829456ced6bedd698c64e7ca82673fbe7b1723e386f922d0a1800d97b4",
    # Generation 50 (#17224): Paired header only.
    50: "b88a1fd54a0297fb3938c370a55ab1a317c009973d26b7e6cb928bb887e14773",
    # Generation 51 (#17757): Cross-harness idle floor.
    51: "b1292339370a47d0ea2d30e29b2a626ac152a8f61459fa0993fa092935d834fc",
    # Generation 52 (#14508, #14518): drain claim integrity and holder line parity
    # (plus the review follow-up: an unexpired restored lease vs a write failure,
    # and only unlinking POSITIVELY identified non-regular objects).
    52: "0b0dcc6723f016775580e533ffb7dc2847e7e913c977cc80afb137b77fb382c5",
    3: "1f653d9b93775149c93838e6c9fbf70b44702341ac94e12f67ddb6480a8f0580",
    4: "cc8e496c03449d28f229cb1474e68c789f81d4d473c3f3a25156e1981ddaf498",
    5: "5b8e434f69f03127ff49787a5584e0c595343dad4a75533ebd3b845d4149aa8e",
    # #9599: the blank session id is normalised at the WIRE (the server's 422 is
    # classified PERMANENT, so an un-normalised blank would strand a capture).
    # The marker moved WITH the bytes: a byte change under an unchanged marker
    # degrades `detect_artifact_install` to `modified-artifact`. ⚠️ Generation 6
    # has NOT shipped (it is introduced by the same unmerged PR), which is the
    # one case where rewriting its entry is legitimate: the never-rewrite rule
    # protects a SHIPPED digest, not an unshipped one.
    #
    # ⚠️ RECOMPUTE AFTER EVERY MERGE OF MAIN. This digest was briefly stale by
    # exactly one merge: a comment-only merge resolution on
    # `tortoise-capture.ts` changed the bytes without changing the marker, the
    # pin kept naming the pre-merge blob, and the install-contract test went red
    # on a tree where the fix itself was correct. A comment-only edit still
    # changes the sha256 — derive it, never assume it:
    #   `sha256sum tortoise/pi-hooks/tortoise-capture.ts`
    # (or `git show HEAD:tortoise/pi-hooks/tortoise-capture.ts | sha256sum`).
    6: "6f8c94b5f333fe571b9e913e9cec17c00d537395bce804290d9f2fe7ca445ae9",
    7: "db6fa30beb67fec50f43e05536c00c9501be066279536b52d69766df62f1ca59",
    # #3515 review: the `capture:` health line also reports the store-sync
    # backstop's dead-letter count (a permanent refusal crosses that file's
    # cursor, so the turns can never re-ship — and the one production caller
    # discards the worker's receipt). Behaviour moved, so the generation moved
    # with it: generation 8.
    8: "90813c2efae5b0be48821b9d1c22eb9dd0754f82057758d1acad46a7c2f12c4d",
    # #3515 review: the extension RECORDS a sweep failure only it can observe (a
    # `node` too old for the shipped worker exits before the CLI's `main` writes
    # anything, leaving an earlier HEALTHY status on disk — the line then reads
    # `capture: OK` over a dead backstop). Generation 8's entry above is kept as
    # it shipped; these bytes are a new generation.
    9: "806a821f6ad94b3334f14a049751bc6628171794989aa7c6997b649128dfdd3b",
    # Generation 10: a sweep's failure is recorded from EVERY path that can
    # produce one. Generation 9 wired the recorder to `exit` only, which a
    # PATH-missing CLI never emits (it emits `error` + `close(-2)`), so a box
    # whose `tortoise` CLI disappeared kept printing `capture: OK` over an inert
    # crash/kill recovery. Generation 10 listens on `close`, records the SIGNAL
    # when a sweep is killed (`code` is null there, which wrote the literal
    # string `exit_null`), and records a spawn failure too.
    10: "f6ddd866ab6a265fb15624e9ed0f8c35315743b109d09c0ad7ea056ae6189502",
    # Generation 11: the extension's record is SUBORDINATE to the CLI's own
    # (`close` fires after `main` has written `reason: worker_missing`, so an
    # unconditional write replaced the named diagnosis with `exit_1` on every
    # graceful failure), the spawn names `--cursor-dir` so the writer and both
    # readers agree under a spool override, and the bookkeeping dir is 0o700 /
    # 0o600 like every sibling writer.
    11: "319994020b7fd5ed368384dee12f620fd89321ed2bd3cff7ed2777115391cec0",
    # Generation 12: exit 0 is CORROBORATED against a fresh status (a zero exit
    # that wrote nothing used to leave the previous verdict standing — the CLI's
    # bookkeeping write is best-effort, and a `tortoise` on PATH that is not the
    # shipped CLI exits 0 without sweeping), and the persisted `reason` is a TOKEN
    # (`no_credential`) rather than the CLI's free-form stderr prose, which the
    # generation-11 precedence fix had let reach the health line.
    12: "e1183607af2862835a4601674be339ef0e9e7593d606e80d968c89862bff450e",
    # Generation 13: the exit-0 corroboration gained a ONE-SECOND tolerance on
    # `at` (a coarse-but-fresh stamp otherwise read as older, and the branch then
    # OVERWROTE a healthy status with `exit_0_without_status` on a box whose
    # backstop worked — a fail-closed over-report, every sweep); the reason
    # fallback strips the punctuation that breaks the health line's
    # comma-delimited grammar (only known classes were tokenised before); and the
    # CLI's writer narrows an EXISTING store directory to 0700 like the
    # extension's does.
    13: "4041c6e2dd02013a65b64169e3a0be98144031b59318f30e09883b6eeb1631f2",
    # Generation 14: the clock tolerance is ONE value (`CLOCK_SLACK_S`) shared by
    # the two arms that compare a persisted `at` with our spawn stamp. Generation
    # 13 added it to the exit-0 arm alone, leaving the precedence arm exact — so
    # on a platform whose `at` resolves to a second (or after a backwards step)
    # the extension stopped recognising the CLI's just-written record as THIS
    # sweep's and overwrote `worker_missing` with `exit_1`, the generation-11
    # defect. The reason sanitiser also moved to the single write site, so
    # `spool.error` (a raw exception message) can no longer bypass it.
    14: "a7b50246ec3edfe989c06c95024c829b1e9674b4140b069deec32d588cd4d3e6",
    # Generation 15: the capture spool's count/byte ceiling ranks entries in TWO
    # CLASSES before age — an already-filed entry (its bytes are on the wire, and
    # the harness's own session log still holds them) is the safe loss and is
    # reaped FIRST, while a never-filed entry is the only copy of a conversation
    # that never reached the graph (#6388).  Generation 14 ranked by age alone,
    # so on a box whose backlog is older than its successes the cap reaped the
    # very backlog it exists to deliver.  The discard line also names the class of
    # loss now (`UNDELIVERED (never filed)` vs `filed`); it is the only surface a
    # cap eviction has.  Behaviour moved, so the generation moves with it.
    # Generation 15's digest was re-cut before it shipped: the review of #10216
    # found the quarantined-log path still unlabelled, so the same unmerged
    # generation gained the `UNREACHABLE` record (and the prose that names its
    # precedence), then lost the `never filed` clause that record first carried
    # — the corrupt meta, the only copy of the filing stamp, is removed at
    # quarantine, so that clause asserted something the code cannot know.  No
    # installed copy can carry generation
    # 15 — it has never been on `main` — so this is the one rewrite the rule
    # below permits, and it is recorded here rather than left to look like a
    # refresh-to-green.
    15: "7fc5bad634e5d33388feab25c1a770403648212e07a648f5c99f23d5564b0a9f",
    # Generation 16: see the pinned pair above — the capture-loss rule change.
    16: "419ca94587d2c2c160d14c93123836a0afacea51ff9ad22352eea39fbe28f52d",
    # Generation 17: the refusal-ledger dedupe (bounded map + one cross-leg key).
    17: "f6aa65ab47fd4779fd9b11a055c86be1ad790a88c8bd7cd6c5456c185c809560",
    # Generation 18: the admission guard answers without re-parsing every meta.
    18: "981a7ce6b153e313197c7e276e7b0f50f2996007ac7b0f809a8788fc1b0c0648",
    # Generation 19 (#11662): the marker moves onto the bytes #11636 landed, plus
    # a ledger paragraph (a comment-only edit STILL changes the sha256 — derive
    # it, never assume it). The 18 entry above stays exactly as it shipped: a
    # shipped digest is never rewritten.
    19: "59da9e75b24e801974edaf4f99d036cb48ccdd662f2cb4713b3db62fe6aaa312",
    # Generation 20 (#12379): the seam PRESERVES the Python drain's
    # `extraction_outcome: "unknown"` marker when it re-snapshots a meta. Both
    # legs write the same spool directory, and `writeSpoolEntry` builds a FRESH
    # meta literal, so before this the next Pi `turn_end` silently erased the
    # marker the drain had stamped — the trace existed only until the session's
    # next turn. BEHAVIOUR MOVED, so the generation moves with it: an installed
    # generation-19 copy still erases the marker, and a byte change under an
    # unchanged generation would read as a user's `modified-artifact`.
    20: "bf1a5b39a0b1433aa6b7e3e9a2231aed974e56f2133cb8f321cdb4de2a00ce9a",
}

#: The READ half of the same Pi seam (#2119) — a SECOND shipped artifact of the
#: SAME generation, graded as one seam by
#: :func:`tortoise.hook_install.contract_version_for` — so "bytes changed,
#: generation left alone" has to be catchable for BOTH halves.  Without an entry
#: here it is not: ``_GENERATION_DIGESTS`` above hashes only
#: ``tortoise-capture.ts``, so a volunteer-only byte edit stays green in this
#: suite and every already-installed copy reads ``modified-artifact`` ("local
#: edit") the moment it is graded (`_grade_optional_artifact`'s byte compare) —
#: the user is told they hand-edited a file they never touched.  Same never-rewrite
#: rule as its sibling: a byte set needs a NEW generation and a NEW entry, and an
#: existing entry is never rewritten.
_READ_SEAM_GENERATION_DIGESTS = {
    # Generation 21 (#11802): the READ half moves with the capture half because
    # they are ONE contract — see the generation-21 note on
    # `_PINNED_PI_SEAM_INSTALL_CONTRACT`. Only the marker changed here (the read
    # seam's behaviour is untouched); an unmoved marker would have made
    # `contract_version_for("pi")` return None, turning every installed pair into
    # an ungradable one.
    21: "c168bb64a7ae7ba837f9c1627b869d356bb88ba573d11412fc243d11ed3066a7",
    # Generation 22 (#12460): only the header line moves — the read half's
    # behaviour is untouched, but `contract_version_for('pi')` grades the PAIR as
    # one contract and answers None when the two markers disagree, so the read
    # seam carries the capture half's number. ⚠️ 22 and not 21 because #12479
    # already shipped 21 (`c168bb64…`); a new byte set needs a NEW entry and that
    # 21 entry stays exactly as it shipped.
    22: "e821f6232bf951fbfd02582dd24451873b051c1441f3917f043533b3ff8f81cc",
    # Generation 24 (#13039): BEHAVIOUR moved on the read half — `degraded_reason`
    # is carried out of the `--json` contract and out of the hosted 200 body,
    # disclosed on the turn (rendered when `volunteer.display` is true, carried
    # silently into the context when it is false), recorded per box, and reported
    # by one `volunteer: …` health line at `session_start`. A generation-23
    # install injects NOTHING on a degraded turn and says nothing about it, so it
    # must read STALE ("reinstall") rather than the user's `modified-artifact`.
    #
    # ⛔ RE-PINNED IN PLACE, not bumped (4a59982c…), and that is legitimate for
    # exactly one reason: generation 24 of the READ half has NEVER SHIPPED — it
    # is created by this same PR — so there is no installed copy whose "local
    # edit" verdict a re-pin could falsify. The entry is still being CREATED. A
    # later byte change to a SHIPPED generation is a BUMP (25 in BOTH Pi
    # artifacts, a new entry here, the paired pin below moved with it).
    24: "c2ca381fb7032049a67a1063d23eaa4979621983f1591e64973c57d2b683503d",
    # Generation 23 (#12603): only the header line moves — the read half's
    # behaviour is untouched, but `contract_version_for('pi')` grades the PAIR as
    # one contract and answers None when the two markers disagree, so the read
    # seam carries the capture half's number. A new byte set gets a NEW entry;
    # the 22 entry stays exactly as it shipped.
    23: "910614227d3c56e21afd22dee1ea6f386934a5aff1483da0b6d925aed2cad771",
    # Generation 25 (#14342 D2): only the header line moves — the read half's
    # behaviour is untouched, but the pair is ONE contract, so the read seam
    # carries the capture half's number.
    25: "6755920e63660716dbe538b2734291c417f89330363afc4a7dd729bbdb6b6a6e",
    # Generation 18: the read seam ships in the wheel at the generation that
    # grades the pair as one seam.  Nothing has shipped, so this entry is CREATED
    # here rather than rewritten.
    #
    # ⛔ RE-PINNED IN PLACE, NOT BUMPED — repeatedly, all inside the review of the
    # PR that CREATES this generation (the hosted `catch` was bare; `describeError`
    # had to render `cause`; the seam had to supply `prior_context`; a mangled
    # line was re-split).  That is legitimate ONLY because of the sentence above:
    # generation 18 of the READ half has never shipped — `tortoise-volunteer.ts`
    # has never been reachable from `main` — so there is no installed copy whose
    # "local edit" verdict a re-pin could falsify.  The entry is still being
    # CREATED, not rewritten.  (The count is deliberately not stated: a
    # hand-written count re-stales on the next commit, which this file has
    # already done twice.)
    #
    # ⛔ THE TEST FOR WHEN THAT STOPS BEING TRUE, stated explicitly: if generation
    # 18 HAS shipped by the time this is read, every re-pin above is a defect,
    # and the correct fix is a BUMP (19 in BOTH Pi artifacts, a new entry here,
    # and the paired pin below moved with it) — a SHIPPED generation's digest
    # must never be rewritten.
    18: "4b78646fbf63a30ce7d4b27107f86a51413273d8548dfb92e56d33aa7a60a2a0",
    # Generation 19 (#11662): the read half's marker moves with the capture
    # half's, because `contract_version_for('pi')` grades the pair as ONE
    # contract (and answers None when the two disagree). Nothing but its header
    # line changes here, so the 18 entry stays exactly as it shipped.
    19: "ce5145601142555e3d63bb8c94d9749b2600244e6b257f2b9639e7cc1fddc26e",
    # Generation 20 (#12379): only the header line moves — the read half's
    # behaviour is untouched, but `contract_version_for('pi')` grades the PAIR as
    # one contract and answers None when the two markers disagree, so the read
    # seam has to carry the capture half's number. A new byte set needs a new
    # entry; the 19 entry above stays exactly as it shipped.
    20: "5737edf7c3e0beaf444f260225897ac508f6dd1424089db16db8ec2af9894190",
    # Generation 26 (#14347 review, cycle 2): header only — the READ half's
    # behaviour is untouched, but `contract_version_for("pi")` grades the PAIR as
    # one contract and answers None when the two markers disagree, so the read
    # seam has to carry the capture half's number. A new byte set needs a new
    # entry; every entry above stays exactly as it shipped.
    26: "67768e816492f6549ab4d9e993a488e624776c08b01bf7b4a97397cfecd3f6cb",
    # Generation 27 (#14347 review, cycle 3, finding F1): header only — the READ
    # half's behaviour is untouched, but `contract_version_for("pi")` grades the
    # PAIR as one contract and answers None when the two markers disagree, so the
    # read seam carries the capture half's number.
    27: "177e63412de8aa70cc78a5d88b4ad2b849a2d05b10fd46b006041a9c7a78c412",
    # Generation 28 (#14347 review, cycle 3, the other three findings): header
    # only, same reason — one seam, one contract number.
    28: "a74b5f43f7878aa3604d96407f94331767a5b741d1381dc11ec125c74b68a45d",
    # Generation 29 (#14347 review, cycle 4, P1): header only, same reason — one
    # seam, one contract number.
    29: "09d28db7e084f4f90cb245d434fa94842071759f826cbd747b0b8eca06212975",
    # Generation 30 (#14347 review, cycle 5): header only, same reason — one
    # seam, one contract number. The capture half now COUNTS a byte-bearing
    # meta-less turn log instead of declining the directory, and its two count
    # operands now name one population; the read half's behaviour is untouched.
    30: "ada4cece48443ed9a47aab3cf77b7739ff1e1b4fc7a305eeba4fbc84871fc477",
    # Generation 31 (#14347 review, cycle 6): header only, same reason — one
    # seam, one contract number. The capture half's strict-arm floor and its
    # prune count moved; the read half's behaviour is untouched.
    31: "700ea54f4e4a67977d59ea883efe0187241602ebb6113e1a24b52c3efc24c042",
    # Generation 32 (#14347 review, cycle 11): header only, same reason — one
    # seam, one contract number. The capture half's `spoolSaturated` count
    # population and its fourth writer disposition moved; the read half's
    # behaviour is untouched.
    32: "708b6a21854982d607610e15da4e7de2c3ff6071102ba0c05726817c8d2493b5",
    # Generation 33 (#14350): header only, same reason — one seam, one contract
    # number. The capture half takes the drain claim and stops charging capacity
    # refusals to entries; the read half's behaviour is untouched.
    # ⛔ SHIPPED on `main` in #14423 — frozen, never rewritten.
    33: "904d2742abf6a167ac8f5f437ae9c23c5d129b269ddd03fcc8dbe150aa195200",
    # Generation 34 (#14480): MARKER-ONLY on the read half — the D1 follow-up's
    # behaviour lives in the capture half — but `contract_version_for("pi")` grades
    # the PAIR as one contract and answers None when the two markers disagree, so
    # the read half carries the same number (the generation-24 precedent).
    34: "469eb352af535d6803f20917f6ab11d1f65b396aec838802fc1a086c7c5211b2",
    # Generation 35 (#15002) SHIPPED on `main` (#15026) — frozen at what main carries.
    35: "4e767754ec0e5b222724e52b2d1913f7d08501697a501f58415182e48409d38a",
    # Generation 36 (#15026 follow-up): the read half has NO behaviour change — the
    # behaviour lives in the capture half — but `contract_version_for("pi")` grades
    # the PAIR as one contract and answers None when the markers disagree, so the
    # read marker moves with it (marker-only bytes).
    36: "9069cc23eba031492177bece2bd51c11d78dae57ea1c69da6e2c1f6f30891bf0",
    # Generation 37 (#14965): the #14509 budget carry — attempt 1 gets exactly
    # `cfg.timeoutMs` and each later attempt what REMAINS, so these bytes moved.
    37: "56e923f63593b326fe5ff7c4e25ebfed89e4fbae60d801b5a363b1a29bbc8708",
    # Generation 38 (#15816): split-plane inject settings + vault-first creds +
    # intent="auto" + visibility="marker" display.
    38: "0c35dae7763fed0d6bbf99e7884d4e72fa3b4284c8d5d880a3c6174f6f1d4ea1",
    # Generation 39 (#15973, `294aad4`): main's shipped bytes — frozen here.
    39: "12745dc48b962924a35360e4653ec45b8420544b678ac3bd3357120102aa4f23",
    # Generation 40 (#14374): the READ half's behaviour is untouched; only the
    # marker moves so `contract_version_for('pi')` still grades the pair as one
    # contract (the capture half is the behavioural change).
    40: "20479ea3b398db80ca51cc972791c6430407b893c1871db4e449c3ca5776e2f6",
    # Generation 41 (#14359 shape 2): the READ half's behaviour is untouched;
    # only the marker moves so `contract_version_for('pi')` grades the pair as
    # one contract (the capture half is the behavioural change).
    41: "efe623e96ba6411b499c633dd4058531bcb3d228a0e1941cff65ec4a21fc9e94",
    # Generation 42 (#16006): the READ half's behaviour is untouched; only the
    # marker moves so `contract_version_for('pi')` still grades the pair as one
    # contract (the capture half carries the queue source-identity fix).
    42: "c9b4128ae12881d6468716123474e09bad81fa66929366aae66110c952096a20",
    # Generation 43 (#16627 / #16006): marker-only move on the read half so the
    # Pi seam pair remains one contract number.
    43: "fa4c2ec19ec04b17304a61de6a058653fdf9c9d94a48292e21f727069453b5c7",
    # Generation 44 (#16627 follow-up): marker-only move on the read half so the
    # Pi seam pair remains one contract number after the shipped generation 43.
    44: "e07565b2508d428cfb2d7fb5be5201228b798b0079f414b8fb5ee87f55558a3c",
    # Generation 45 (#17320): marker-only move on the read half for pair parity.
    45: "29ffba9080caef6d9dbbdb047e80b11337ffb3e139728891564f53afd9f42697",
    # Generation 46 (#15030): route interactive Pi volunteer status lines to
    # ctx.ui.setStatus + volunteer-status.log (0o600) instead of console.log.
    46: "e97a45c3c1adc360fc40de9788112e824bc56770e976851b2420085bb7b96886",
    # Generation 47 (#17470): paired header only.
    47: "9c04e236c8281b7ec16d0c0b0b49e506dc5ac7c7740cf4939ebea0cc66385e27",
    # Generation 48 (#11674): Paired header only.
    48: "a9fbd483fbeae011f9456de8274927c167f4260b8efa847f4f31f15810ffe16f",
    49: "1cec55ea699e7513ac2fdcdc5e903297e665d7678e8cd93c8b42451c1b74f4a7",
    # Generation 50 (#17224): Forward session_id on digest reads.
    50: "85f845ad0e205c2a6f16d7555637305dfac50490d7aeb74031fe3d2f8ce9ea23",
    # Generation 51 (#17757): Paired header only.
    51: "e73859beabd3824048636a57b285e934e6eea125d8e33881e59f9ed13d68be23",
    # Generation 52 (#14508, #14518): Paired header only.
    52: "d874c0f7d1c95edc88030d5a4ac63e816e532f60eba9664e1f18cd16fb2d12ac",
}

#: The paired pin for the read half, mirroring
#: ``_PINNED_PI_SEAM_INSTALL_CONTRACT`` above (and pinned to the SAME number,
#: asserted by the test below: one seam, one contract).
_PINNED_PI_READ_SEAM_INSTALL_CONTRACT = (
    52,
    "d874c0f7d1c95edc88030d5a4ac63e816e532f60eba9664e1f18cd16fb2d12ac",
)


def test_a_shipped_pi_seam_byte_change_moves_the_generation():
    """A shipped-artifact edit that leaves the generation alone is a regression.

    The generation pin above tracks whatever number is current, and the
    installed-artifact tests elsewhere install the SHIPPED bytes (byte-identical
    by construction), so neither can see the shape #3512 shipped: bytes changed,
    marker unchanged.  This pins the pair so the two can never move apart
    silently — the generation alone catches a revert, the digest catches a byte
    change, and only BOTH moving together is green.

    Measured consequence: the pre-#3512 shipped bytes (``git show
    origin/main:tortoise/pi-hooks/tortoise-capture.ts``, generation 3, sha256
    ``1f653d9b…0580``) are a generation behind this file, so an install made
    from them reads ``stale-artifact`` ("reinstall") rather than a false "local
    edit"; a byte change that leaves the generation alone is what reads
    ``modified-artifact``, and the sibling
    ``test_a_same_generation_header_edit_reads_as_a_local_edit`` below executes
    that classification.  Moving both together is what keeps an install from
    carrying either accusation.

    Mutation: revert the header to the pre-#3512 text (``1f653d9b…0580``,
    generation 3) with this pair left alone — this REDs on the pair, because the
    marker moved; rewrite the pair's digest for a prose edit and leave the
    generation alone — this REDs on ``_GENERATION_DIGESTS``.  Rewriting BOTH is not
    caught here: what one commit can enforce is that the pair alone does not
    certify a byte set, not that a past entry was never rewritten.
    """
    generation, digest = _PINNED_PI_SEAM_INSTALL_CONTRACT
    shipped = hook_install.read_hook_version(_PI_SRC)
    actual = hashlib.sha256(_PI_SRC.read_bytes()).hexdigest()
    assert actual == _GENERATION_DIGESTS.get(shipped), (
        f"generation {shipped} has no recorded digest, or its bytes have changed: "
        f"shipped bytes hash to {actual}, recorded "
        f"{_GENERATION_DIGESTS.get(shipped)}.  A byte change belongs in a NEW "
        "generation — bump `tortoise-hook-version`, add its digest to "
        "_GENERATION_DIGESTS, and update the pair above; never rewrite an "
        "existing generation's entry.")
    assert (shipped, actual) == (generation, digest), (
        "the shipped Pi seam's install contract moved: "
        f"(generation, sha256) is {(shipped, actual)}, pinned "
        f"{(generation, digest)}.  A BYTE change at an unchanged generation is "
        "read as `modified-artifact` (\"local edit\") by every install made "
        "from the previous bytes, so move the generation (tortoise-hook-version) "
        "and update _EXPECTED_INSTALL_CONTRACT + this pair in the same commit.")


def test_the_two_legs_state_the_SAME_addsEntry_operand_rule():
    """#14347 review, cycle 7, finding 1: one seam, one wording.

    ``adds_entry`` / ``addsEntry`` is the POST-WRITE entry count — the write path
    passes ``not entry_on_disk`` / ``!entryOnDisk`` — so an unreadable, corrupt or
    meta-less-log REPLACEMENT adds nothing.  Cycle 5 removed the older operand
    (``prior is None``) from BOTH legs' code, but only the Python leg's
    explanatory comment was rewritten: the Pi leg went on claiming an unreadable
    meta does still add one to the count, twelve lines above a block stating the
    opposite.  A reviewer read that as an open finding in two consecutive cycles,
    which is exactly what a reader does — two legs, two rules, believe whichever
    you open first.

    A comment cannot be graded by behaviour, so it is graded as text: the
    retracted sentence must be ABSENT from both legs and the post-write rule
    PRESENT in both.  Mutation (the shape a careless revert of cycle 5
    produces): restore the retracted sentence on either leg — this REDs while
    every behavioural row in the repo stays green.

    ⛔ THE POSITIVE HALF IS ANCHORED TO THE OPERAND SENTENCE, NOT TO A PHRASE
    THAT ALSO LIVES ELSEWHERE (#14347 review, cycle 10, finding 1).  This row
    used to assert the unbounded phrase ``POST-WRITE entry count``, which each
    leg ALSO writes in its unrelated write-path comment
    (``capture_spool.py:2622``, ``tortoise-capture.ts:2807``) — measured:
    deleting the whole operand sentence from either leg left the row GREEN, so
    the pin reliably stopped the retracted wording (the harm that actually hit)
    and said nothing about its precondition.  Each leg is now keyed on its own
    operand sentence — ``adds_entry=True`` / ``addsEntry is `true` only when the
    session is not on disk at all`` — which states the operand, names the
    question the operand answers, and occurs exactly ONCE per file.  The
    ``count(anchor) == 1`` half is what keeps it unique: a second, unrelated
    copy of the sentence would silently re-create the vacuity.

    Mutation (measured on this head, mutant then reverted byte-identically):

    * re-insert ``still ADDS one to the count`` on either leg → RED;
    * delete/rewrite the operand sentence on either leg, leaving the write-path
      ``POST-WRITE entry count`` comment intact → RED (it was GREEN before this
      fix — that is the finding);
    * duplicate the operand sentence elsewhere in a leg → RED on the
      ``count(anchor) == 1`` half.
    """
    retracted = "still ADDS one to the count"
    # (leg, path, the leg's OWN operand sentence — unique, and deleted by the
    # exact mutation the retracted sentence is the precondition of).
    legs = (
        (
            "Pi capture seam",
            _PI_SRC,
            "`addsEntry` is `true` only when the session is not on disk at all",
        ),
        (
            "Python spool writer",
            _REPO_ROOT / "tortoise" / "capture_spool.py",
            "`adds_entry=True` only when the session is not on disk at all",
        ),
    )
    for leg, path, operand_rule in legs:
        assert path.is_file(), f"{leg}: {path} is missing"
        # Collapse the comment wrapping: the two legs' lines are not identical.
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert retracted not in text, (
            f"{leg} ({path}) restates the retracted `adds_entry` operand: "
            f"{retracted!r}.  It is the POST-WRITE entry count (`not "
            "entry_on_disk`), so an unreadable/corrupt/meta-less-log "
            "REPLACEMENT adds NOTHING — cycle 5 removed that operand from both "
            "legs' code, and both legs' comments must say so.")
        found = text.count(operand_rule)
        assert found == 1, (
            f"{leg} ({path}) must state the `adds_entry` operand rule exactly "
            f"ONCE, in the operand's own sentence: {operand_rule!r} — found "
            f"{found} occurrence(s).  Zero means the operand sentence was "
            "deleted or reworded (a deleted sentence is how the contradictory "
            "one got back in: the two legs are ONE contract, so a reader of "
            "either must get the same operand).  More than one means an "
            "unrelated copy now satisfies this pin — which is exactly how the "
            "previous form of this row went vacuous (#14347 review, cycle 10, "
            "finding 1): `POST-WRITE entry count` also appears in each leg's "
            "write-path comment, so the operand sentence could be deleted "
            "while the row stayed green.")


def test_a_shipped_pi_read_seam_byte_change_moves_the_generation():
    """#2119 review finding 2: the READ half's bytes are pinned too.

    ``contract_version_for("pi")`` grades the pair as ONE seam, but every byte
    pin in this file hashed only ``tortoise-capture.ts``.  So a volunteer-only
    edit under an unchanged marker stayed green here while every installed copy
    of the read seam read ``modified-artifact`` — "marker matches (18) but its
    bytes differ from the shipped read seam (local edit)" — on the next
    ``doctor`` / ``hooks status``: the user is told they hand-edited a file they
    never touched, which is verbatim the shape the sibling test above exists to
    prevent for the capture half.

    Three coupled facts, because any one alone is certifiable by editing one
    constant:

    * the shipped bytes hash to the recorded digest for the shipped generation;
    * ``(generation, digest)`` equals the paired pin; and
    * the pin's generation is the capture half's — the pair declares ONE
      contract number, which is what `contract_version_for` resolves.

    Mutation (executed, not asserted): append one comment line to
    ``tortoise/pi-hooks/tortoise-volunteer.ts`` with the marker untouched — this
    REDs on the digest while the rest of this suite and
    ``tests/test_pi_volunteer_seam.py`` stay green, which was the gap.
    """
    src = _PI_READ_SEAM_SRC
    assert src is not None and src.is_file(), (
        "the Pi contract's `volunteer_source` must resolve to the shipped read "
        f"seam (got {src}) — `tortoise install pi` reads it from the package")
    generation, digest = _PINNED_PI_READ_SEAM_INSTALL_CONTRACT
    shipped = hook_install.read_hook_version(src)
    actual = hashlib.sha256(src.read_bytes()).hexdigest()
    assert actual == _READ_SEAM_GENERATION_DIGESTS.get(shipped), (
        f"generation {shipped} of the Pi READ seam has no recorded digest, or "
        f"its bytes have changed: shipped bytes hash to {actual}, recorded "
        f"{_READ_SEAM_GENERATION_DIGESTS.get(shipped)}.  A byte change belongs "
        "in a NEW generation — bump `tortoise-hook-version` in BOTH Pi artifacts, "
        "add its digest to _READ_SEAM_GENERATION_DIGESTS, and update the pair "
        "below; never rewrite an existing generation's entry.")
    assert (shipped, actual) == (generation, digest), (
        "the shipped Pi READ seam's install contract moved: "
        f"(generation, sha256) is {(shipped, actual)}, pinned "
        f"{(generation, digest)}.  A BYTE change at an unchanged generation is "
        "read as `modified-artifact` (\"local edit\") by every install made from "
        "the previous bytes, so move the generation and update this pair in the "
        "same commit.")
    assert shipped == _PINNED_PI_SEAM_INSTALL_CONTRACT[0], (
        "the two halves of the Pi seam must declare ONE generation — the read "
        f"seam is pinned at {shipped}, the capture half at "
        f"{_PINNED_PI_SEAM_INSTALL_CONTRACT[0]}.  `contract_version_for('pi')` "
        "returns None when they disagree, which turns every installed pair into "
        "an ungradable one.")
    assert hook_install.contract_version_for("pi") == shipped, (
        "the generation this pin records is not the one the installer/doctor "
        "actually grade — `contract_version_for('pi')` reads BOTH artifacts and "
        "is what `hooks status` prints and `doctor` step 7 compares against")


def test_a_same_generation_header_edit_reads_as_a_local_edit(tmp_path):
    """The mechanism the pair above protects, executed rather than described.

    A copy whose marker is CURRENT and whose bytes differ by one comment line
    is ``modified-artifact`` — blocking, i.e. the user is told they hand-edited
    a file they never touched — while the unedited shipped bytes read as having
    no findings at all.  That asymmetry is why a prose-only edit to this
    artifact still has to move the generation.

    Mutation: make the byte-compare branch report ``stale-artifact`` instead of
    ``modified-artifact`` in ``detect_artifact_install`` — this REDs.
    """
    shipped = _PI_SRC.read_text(encoding="utf-8")
    marker = "// tortoise-capture — the in-repo Pi capture extension"
    assert marker in shipped, (
        "the fixture edit no longer matches the shipped header — re-anchor it")
    edited = shipped.replace(marker, "// tortoise-capture — an edited header", 1)

    ext_dir = tmp_path / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    installed = ext_dir / capture_install.PI_EXTENSION_NAME

    installed.write_text(edited, encoding="utf-8")
    assert (hook_install.read_hook_version(installed)
            == hook_install.read_hook_version(_PI_SRC)), (
        "the fixture must keep the SHIPPED generation — that is the shape under "
        "test; a marker edit would classify as stale instead")
    assert ("modified-artifact", True) in [
        (f.kind, f.blocking)
        for f in hook_install.detect_artifact_install(ext_dir, "pi")], (
        "a same-generation byte edit must read as a blocking local-edit finding")

    installed.write_text(shipped, encoding="utf-8")
    assert hook_install.detect_artifact_install(ext_dir, "pi") == [], (
        "the shipped bytes must read as CURRENT — the install tests rely on it")


def test_pi_seam_generation_moved_past_the_unchecked_store_generation():
    """#5109 added a behavioural edit to the shipped Pi artifact — the
    read-side credential-store mode warning in ``resolveConfig`` — so the
    install-contract generation must sit ABOVE the one that shipped without it
    (2), or an already-installed copy reads as neither stale nor current.

    Why this exists as well as the literal pin above: the pin tracks whatever
    number is current, so a lane that edits the seam's BEHAVIOUR and forgets to
    bump leaves BOTH the code and the pin at 2 and the pair stays green — the
    exact failure that shipped here.  The claude seam already has this gate
    (``tests/test_3796_probe_not_serialized.py::
    test_the_shipped_generation_was_bumped_for_this_behaviour_change``) with a
    ``shipped > 10`` floor; the Pi seam had none, so the hazard was recorded
    and then not mechanised.

    Measured consequence the floor prevents: at generation 2 a drifted-mode
    install falls to ``detect_artifact_install``'s byte-compare branch and is
    reported ``modified-artifact`` — "marker matches (2) but its bytes differ
    from the shipped seam (local edit)" — so every existing Pi user is told
    they made an edit they did not make, and the generation stops being a
    comparable across installs.

    Mutation: revert the marker to 2 — this REDs even if a lane also re-edits
    the literal pin to 2, which is the point: the floor is a second,
    independent witness that the generation moved for a behavioural edit.
    """
    shipped = hook_install.read_hook_version(_PI_SRC)
    assert shipped is not None, "the Pi seam lost its install-contract marker"
    assert shipped > 2, (
        "#5109 changes the seam's read-path BEHAVIOUR, so the install-contract "
        f"generation must move past 2; it is {shipped}")


def test_pi_contract_is_pinned_to_the_installer_artifact():
    """The contract registry names the SAME file the installer writes, so the
    drift detector can never inspect a path the installer does not produce.

    Mutation: hardcode a literal in ``capture_install.PI_EXTENSION_NAME``
    (drop the derivation from the registry) and change the registry basename —
    parity REDs.  The derivation is what makes them one fact; the equality
    below is the assertion that it is still there.
    """
    contract = hook_install.ARTIFACT_CONTRACTS["pi"]
    assert contract.install_name == contract.source.name, (
        "the detector must probe the shipped artifact's own basename, or it "
        "inspects a file the installer would never write")
    assert contract.install_name == capture_install.PI_EXTENSION_NAME
    assert contract.source == _PI_SRC
    assert contract.source.relative_to(_REPO_ROOT).as_posix() == (
        CAPTURE_SEAM["pi"])


def test_pi_installed_seam_is_read_as_current(home):
    """The installer's own output is "current" to the artifact detector — the
    same property ``detect_install`` has for the three shell seams, so
    ``session verify --harness pi`` cannot report a fresh install as stale.

    Mutation: make ``detect_artifact_install`` compare against a different
    generation than the shipped marker — a fresh install reports drift.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    assert hook_install.detect_artifact_install(root, "pi") == [], (
        "the installer produced a Pi seam the drift detector calls drifted")


def test_pi_stale_installed_seam_is_reported_not_silent(home):
    """The failure this contract exists to catch (#4680): an installed Pi seam
    from an older generation captures with the old logic and NO surface says
    so.  Both shapes of stale must be BLOCKING findings — a marked-but-older
    copy (``stale-artifact``) and the pre-contract copy that has no marker at
    all (``unversioned-artifact``).

    Mutation: make ``detect_artifact_install`` return ``[]`` for a Pi root
    that is present (the pre-#4680 ``_static_findings`` behaviour) — this
    REDs on both the stale and the unversioned leg.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    installed = root / capture_install.PI_EXTENSION_NAME

    # (a) a marked copy from an OLDER generation
    installed.write_text(
        "// tortoise-hook-version: 0\n" + "// body\n", encoding="utf-8")
    findings = hook_install.detect_artifact_install(root, "pi")
    blocking = [f for f in findings if f.blocking]
    assert [f.kind for f in blocking] == ["stale-artifact"], findings
    assert "current is" in blocking[0].detail

    # (b) the pre-contract copy: a REAL seam with its marker stripped, so it
    # is ours by body signature (`_looks_like_our_script`) but declares no
    # generation — the population #4680 was filed about.
    installed.write_text(_pi_seam_without_marker(), encoding="utf-8")
    findings = hook_install.detect_artifact_install(root, "pi")
    blocking = [f for f in findings if f.blocking]
    assert [f.kind for f in blocking] == ["unversioned-artifact"], findings
    assert "tortoise install pi" in blocking[0].detail, (
        "a stale finding must name the sanctioned repair, or verify reports a "
        "problem with no path out")


def test_pi_foreign_artifact_is_reported_foreign_not_unversioned(home):
    """A file at the Pi extension path that is NOT a Tortoise seam must be
    classified foreign, not as a pre-contract copy of ours — the shell half
    makes the same distinction (``foreign-script``).  Mislabeling it as ours
    would make the installer REPLACE the foreign file (keeping a ``.bak`` of
    the bytes) under an instruction that says "reinstall"; labeling it
    foreign routes the user to the loud, correct instruction instead.

    Mutation: drop the ``_looks_like_our_script`` ownership sniff (treat every
    unmarkered file as ours) — this REDs with ``unversioned-artifact``.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    (root / capture_install.PI_EXTENSION_NAME).write_text(
        "// some other product extension\nexport default () => {};\n",
        encoding="utf-8")
    findings = hook_install.detect_artifact_install(root, "pi")
    blocking = [f for f in findings if f.blocking]
    assert [f.kind for f in blocking] == ["foreign-artifact"], findings


def test_pi_symlinked_seam_is_judged_on_its_target(home):
    """A symlink install (the shape the issue's notes describe for a dev
    checkout) is reported on the RESOLVED bytes: a symlink to the shipped
    seam is current, a symlink to an OLD copy is BLOCKING stale, and a broken
    symlink is neither missing nor current.

    Mutation: skip the version comparison for a symlink (return only the
    non-blocking ``symlinked-artifact`` note) — a symlink to a stale checkout
    reads as current and this REDs.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    installed = root / capture_install.PI_EXTENSION_NAME
    installed.unlink()

    # (i) symlink to the SHIPPED seam — current, with only the non-blocking note
    installed.symlink_to(_PI_SRC)
    findings = hook_install.detect_artifact_install(root, "pi")
    assert [f.kind for f in findings if f.blocking] == [], findings
    assert [f.kind for f in findings] == ["symlinked-artifact"], findings

    # (ii) symlink to an OLD copy — the target's generation is what counts
    old = home / "old-seam.ts"
    old.write_text(_pi_seam_without_marker(), encoding="utf-8")
    installed.unlink()
    installed.symlink_to(old)
    blocking = [f for f in hook_install.detect_artifact_install(root, "pi")
                if f.blocking]
    assert [f.kind for f in blocking] == ["unversioned-artifact"], blocking

    # (iii) a BROKEN symlink is its own finding, never `missing-artifact`
    installed.unlink()
    installed.symlink_to(home / "gone.ts")
    findings = hook_install.detect_artifact_install(root, "pi")
    assert [f.kind for f in findings] == ["symlinked-artifact"], findings
    assert "broken symlink" in findings[0].detail


def test_pi_absent_seam_is_a_blocking_missing_finding(tmp_path):
    """A Pi root with no seam must still be reported — the detector may not
    trade the old ``missing-extension`` signal away for the version check.

    Mutation: return only version findings (drop the existence check) — a
    missing seam reads as current and verify fires nothing.
    """
    findings = hook_install.detect_artifact_install(tmp_path, "pi")
    assert [f.kind for f in findings] == ["missing-artifact"]
    assert findings[0].blocking


def test_artifact_registry_and_the_installer_agree_on_root_and_name():
    """The registry is a SINGLE source of truth for the whole contract: which
    harnesses exist, where each installs, and what file it installs under.

    Mutation: add a contract whose key names a different harness than its own
    `harness` field, register an artifact for a harness that also has a shell
    layout, or let `root_relpath` disagree with `pi_home` — each assertion
    below REDs, and each failure is a silent-omission bug (doctor and
    `session verify` would probe a path no installer writes).
    """
    from tortoise import hook_install
    assert "pi" in hook_install.ARTIFACT_CONTRACTS
    for key, contract in hook_install.ARTIFACT_CONTRACTS.items():
        assert contract.harness == key, (
            f"ARTIFACT_CONTRACTS[{key!r}].harness is {contract.harness!r} — "
            "a mismatch makes the registry unusable as a lookup table")
        assert key not in hook_install.HARNESS_LAYOUTS, (
            f"{key!r} has BOTH a shell layout and an artifact contract — a "
            "caller must be able to tell the two seam classes apart")
        assert contract.source.name == contract.install_name
    assert hook_install.artifact_root("pi", Path("/tmp/home")) == (
        Path("/tmp/home") / ".pi" / "agent" / "extensions")
    assert hook_install.artifact_root("pi", Path("/tmp/home")) == (
        capture_install.pi_home(Path("/tmp/home")))
    assert hook_install.artifact_root("claude", Path("/tmp/home")) is None, (
        "a layout-only harness must not answer with an artifact root")


def test_read_hook_version_reports_an_unrepresentable_marker_as_unmarkered(
        home):
    """#3928: `read_hook_version`'s documented contract is that it returns
    None, never raises.  A marker with more digits than CPython will convert
    (`sys.get_int_max_str_digits()`, 4300 by default) makes `int()` raise
    ValueError, and #4680 wires the reader to a USER-EDITABLE artifact at
    ``~/.pi/agent/extensions/`` — so a corrupt seam must still classify as
    unmarkered rather than unwind the detector.

    Mutation: `return int(matches[0])` with no guard — install a marker of
    5000 digits and this REDs with `ValueError`.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    installed = root / capture_install.PI_EXTENSION_NAME
    # The shipped BODY with only the marker line replaced, so the file is still
    # recognisably ours (`_looks_like_our_script`) — otherwise the assertion
    # below would be about a foreign file, not about the marker.
    installed.write_text(
        "\n".join(
            "// tortoise-hook-version: " + "9" * 5000
            if line.startswith("// tortoise-hook-version:") else line
            for line in installed.read_text(encoding="utf-8").splitlines()
        ) + "\n",
        encoding="utf-8")

    assert hook_install.read_hook_version(installed) is None
    blocking = [f for f in hook_install.detect_artifact_install(root, "pi")
                if f.blocking]
    assert [f.kind for f in blocking] == ["unversioned-artifact"], blocking


def test_read_hook_version_returns_none_for_a_non_searchable_parent(tmp_path):
    """The reader's only failure signal is `None` (#4680 review).

    `Path.is_file` re-raises EACCES — pathlib ignores ENOENT, ENOTDIR, EBADF
    and ELOOP only — so a non-searchable parent reached every caller as
    `PermissionError`, contradicting the docstring this reader is trusted on.
    The reader is wired to a USER-EDITABLE artifact, so `None` must be the
    whole of its failure surface.

    Mutation: move `p.is_file()` back OUTSIDE the `try` — this REDs with
    `PermissionError` instead of returning None.
    """
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses the permission bits")
    locked = tmp_path / "locked"
    locked.mkdir()
    target = locked / "session-start.sh"
    target.write_text("# tortoise-hook-version: 3\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        assert hook_install.read_hook_version(target) is None
    finally:
        locked.chmod(0o700)


def test_pi_artifact_kinds_are_reported_on_the_finding_they_describe(home):
    """Every artifact kind the seam can report is pinned behaviourally.

    Only `stale-artifact` had one, so a `<`↔`>` swap (ahead), a `!=`↔`==` swap
    on the byte compare (modified), or a dropped structural branch all
    survived the suite — the shape of a finding is part of its contract.

    Mutation: compare the marker with `>` instead of `<` → the ahead arm REDs;
    compare bytes with `==` instead of `!=` → the modified arm REDs.
    """
    res = install_capture("pi", home=home)
    assert res.ok, res.error
    root = capture_install.pi_home(home)
    installed = root / capture_install.PI_EXTENSION_NAME
    current = hook_install.contract_version_for("pi")
    shipped = installed.read_text(encoding="utf-8")

    def kinds() -> dict[str, bool]:
        return {f.kind: f.blocking
                for f in hook_install.detect_artifact_install(root, "pi")}

    # A NEWER marker than the contract is ahead, and non-blocking: the seam is
    # not from this checkout, so the repair must not call it stale.
    installed.write_text(
        shipped.replace(f"tortoise-hook-version: {current}",
                        f"tortoise-hook-version: {current + 1}"),
        encoding="utf-8")
    assert kinds() == {"ahead-artifact": False}, kinds()

    # The SAME marker with different bytes is ours but drifted, and it blocks.
    installed.write_text(shipped + "// drifted\n", encoding="utf-8")
    assert kinds() == {"modified-artifact": True}, kinds()

    # A directory at the artifact path is structural, not a version state.
    installed.unlink()
    installed.mkdir()
    assert kinds() == {"not-a-regular-file": True}, kinds()


def test_manual_fix_predicate_covers_both_seam_classes():
    """`is_manual_fix` is the ONE declaration of "the automated repair refuses
    this kind", consulted by `hooks status` and by `doctor`.  It must know the
    artifact kinds too: `tortoise install pi` refuses a foreign or unreadable
    artifact / non-regular file / out-of-HOME symlink exactly as `hooks
    upgrade` refuses their shell siblings.

    Mutation: drop `foreign-artifact` (or a shared structural name) from
    `MANUAL_FIX_KINDS` — the doctor/status test that checks the hint does not
    name a refusing command REDs.
    """
    for kind in ("foreign-script", "foreign-artifact", "not-a-regular-file",
                 "not-readable", "unreadable-settings", "symlinked-artifact",
                 "symlinked-script", "symlinked-settings",
                 "symlinked-install"):
        assert hook_install.is_manual_fix(kind), kind
    for kind in ("stale-script", "stale-artifact", "unversioned-script",
                 "unversioned-artifact", "modified-script",
                 "modified-artifact", "ahead-script", "ahead-artifact"):
        assert not hook_install.is_manual_fix(kind), kind


def test_pi_symlinked_install_root_is_noted_as_uninstallable(home):
    """A symlinked install ROOT is refused by `install_capture` (it will not
    write through a symlink, in-HOME or out), so the detector must SAY so —
    otherwise `doctor` recommends `tortoise install pi` for a command that
    refuses (the artifact peer of `detect_install`'s `symlinked-install`).

    Mutation: drop the root-symlink check — the root link is invisible
    (`missing-artifact` only), and the doctor hint test REDs.
    """
    real = home / "checkout-extensions"
    real.mkdir(parents=True)
    (home / ".pi" / "agent").mkdir(parents=True)
    root = home / ".pi" / "agent" / "extensions"
    root.symlink_to(real)
    (real / "tortoise-capture.ts").write_text(
        "// tortoise-hook-version: 0\n// tortoise session\n", encoding="utf-8")

    findings = hook_install.detect_artifact_install(root, "pi")
    kinds = [f.kind for f in findings]
    assert "symlinked-install" in kinds, findings
    note = next(f for f in findings if f.kind == "symlinked-install")
    assert not note.blocking, "a symlink note is informational, not blocking"
    assert hook_install.is_manual_fix("symlinked-install")
    # The stale bytes inside are still reported: the note never masks drift.
    assert "stale-artifact" in kinds, findings
    # And the installer really refuses it — the note must not lie.
    res = install_capture("pi", home=home)
    assert not res.ok, res.actions
    assert "symlink" in (res.error or "").lower(), res.error


# ── #5351: the drift/repair surface must cover the Pi artifact seam ────────
#
# `hooks status`/`hooks upgrade` resolved through `get_layout` alone, so a Pi
# seam the verifier reports as stale had NO working repair, and `status` could
# not even name the harness.  These tests pin the ARTIFACT half of the fix:
# `detect_artifact_install` stays the ONE detector (never a second opinion
# about the same bytes) and the repair is the installer that already owns them
# (`install_capture`), never a second writer.  They are the CLI peers of the
# codex/cursor `..._hooks_status_reports_the_install_as_current` tests above.


def _stale_pi_seam(home: Path) -> Path:
    """Install Pi's seam, then overwrite it with verifiably OLDER bytes.

    Returns the installed artifact path.  The marker is generation 0 — older
    than whatever the shipped seam declares — so the drift is real whatever
    the current generation is (a literal generation here goes stale silently
    on every deliberate bump, the way #4544 left two assertions behind).
    """
    assert install_capture("pi", home=home).ok
    installed = (capture_install.pi_home(home)
                 / capture_install.PI_EXTENSION_NAME)
    installed.write_text("// tortoise-hook-version: 0\n// tortoise session\n",
                         encoding="utf-8")
    return installed


@pytest.mark.parametrize("shape", ["absent", "renameable", "taken", "file_taken",
                                   "symlink", "symlink_taken",
                                   "disabled_symlink_loaded"])
def test_pi_legacy_obstacle_matches_the_installers_own_refusal(shape, home):
    """The hint predicate is a MIRROR of the installer's own refusal, so pin
    the mirror to the thing it mirrors.

    Over every legacy shape, the `hooks status`/`doctor` predicate must say
    "blocked" exactly when `install_capture` refuses with the legacy collision
    — a mirror that drifts tells the user to run a command that refuses (the
    #3713 class this predicate exists for).

    Mutation: drop the `not legacy.is_symlink()` exemption (the symlink shapes
    then block a repair the installer performs), or widen `is_dir()` to
    `exists()` (a regular FILE at the legacy name — `file_taken` — is IGNORED
    by the installer, but `exists()` would call it a collision); either REDs.
    Dropping the `disabled_symlink_loaded` clause REDs the new shape: the hint
    goes quiet while the installer refuses, repeatedly (#14342 round 9,
    finding 4).
    """
    ext = home / ".pi" / "agent" / "extensions"
    ext.mkdir(parents=True)
    legacy = ext / capture_install.LEGACY_PI_DIRNAME
    disabled = ext / capture_install.PI_DISABLED_DIRNAME
    target = home / "checkout"
    target.mkdir()
    if shape in ("renameable", "taken"):
        legacy.mkdir()
    if shape == "file_taken":
        # A regular file is neither unlinked (not a symlink) nor renamed (not a
        # directory): `_install_pi` ignores it and never refuses.
        legacy.write_text("not a directory\n", encoding="utf-8")
    if shape in ("symlink", "symlink_taken"):
        legacy.symlink_to(target, target_is_directory=True)
    if shape in ("taken", "file_taken", "symlink_taken"):
        disabled.mkdir()
    if shape == "disabled_symlink_loaded":
        # #14342 round 9, finding 4: the STICKIEST refusal the installer has.
        # `_retire_pi_entry` renames the LINK, and a suffixed link to a
        # directory is still resolved through `resolveExtensionEntries`, so the
        # installer refuses before mutating — and refuses again on every re-run.
        # The mirror used to answer "no obstacle" here, so `hooks status`
        # recommended a verb that could never succeed.
        (target / "index.ts").write_text("// legacy producer\n")
        disabled.symlink_to(target, target_is_directory=True)

    obstacle = capture_install.legacy_extension_obstacle("pi", ext)
    # The installer's REAL verdict, write-free: `--dry-run` runs every guard
    # (`_preflight_probe`, the legacy disable) and writes nothing.
    res = install_capture("pi", home=home, dry_run=True)
    installer_refuses = (not res.ok) and "legacy" in (res.error or "")

    assert bool(obstacle) == installer_refuses, (
        f"shape={shape}: obstacle={obstacle!r} but the installer said "
        f"ok={res.ok} error={res.error!r}")
    if obstacle:
        assert capture_install.PI_DISABLED_DIRNAME in obstacle, obstacle
    assert capture_install.legacy_extension_obstacle("claude", ext) == ""


def test_artifact_home_is_the_inverse_of_artifact_root(home):
    """`artifact_home` must invert `artifact_root` EXACTLY.

    It is what maps a `--dir` back to the HOME the installer writes under, so
    a mismatch installs into a different tree than the directory the user
    named — the silent no-capture class the seam exists to prevent.

    Mutation: return the root itself (or the wrong ancestor depth) — the
    `--dir` CLI test and this RED."""
    root = hook_install.artifact_root("pi", home)
    assert hook_install.artifact_home("pi", root) == home
    assert hook_install.artifact_home("pi", home / "elsewhere") is None
    assert hook_install.artifact_home("claude", root) is None


def test_pi_hooks_status_reports_the_install_as_current(cli):
    """`tortoise hooks status --harness pi` names the harness instead of
    rejecting it, and reads a fresh install as current — the positive control
    that the new branch is not simply always-failing.

    Mutation: route `pi` back through `get_layout` (the pre-#5351 wiring) —
    the CLI exits 1 with `unknown harness 'pi'` and this REDs."""
    run, _root, home = cli
    assert install_capture("pi", home=home).ok

    r = run("hooks", "status", "--harness", "pi")

    assert r.returncode == 0, r.stderr
    assert "unknown harness" not in (r.stdout + r.stderr), r.stderr
    assert "are current" in r.stdout, r.stdout


def test_pi_hooks_status_reports_stale_drift_through_the_shared_detector(cli):
    """A stale Pi seam is REPORTED, with the SAME finding `session verify`
    grades it with — one detector, two consumers, never a second opinion.

    Mutation: give `hooks status` its own Pi check (or answer "current" for a
    present artifact) — the printed kinds stop matching
    `detect_artifact_install` and this REDs."""
    run, _root, home = cli
    _stale_pi_seam(home)
    root = capture_install.pi_home(home)

    r = run("hooks", "status", "--harness", "pi")

    assert r.returncode == 1, r.stdout
    assert "stale-artifact" in r.stdout, r.stdout
    expected = {f.kind for f in hook_install.detect_artifact_install(root, "pi")
                if f.blocking}
    assert expected == {"stale-artifact"}, expected


def test_pi_hooks_upgrade_repairs_a_stale_seam(cli):
    """The repair path `hooks status` NAMES must actually repair: the hint is
    only honest if `hooks upgrade --harness pi` re-copies the shipped
    artifact, and its dry run is write-free.

    Mutation: make the artifact upgrade a no-op (or point at `tortoise install
    pi` without running it) — the seam stays stale, `status` still exits 1,
    and this REDs."""
    run, _root, home = cli
    installed = _stale_pi_seam(home)

    before = run("hooks", "status", "--harness", "pi")
    assert before.returncode == 1, before.stdout
    assert "hooks upgrade --harness pi" in before.stdout, (
        "a FAIL must name the repair that works:\n" + before.stdout)

    dry = run("hooks", "upgrade", "--harness", "pi", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "would install" in dry.stdout, dry.stdout
    assert installed.read_bytes() != _PI, "the dry run wrote the artifact"

    r = run("hooks", "upgrade", "--harness", "pi")

    assert r.returncode == 0, r.stderr
    assert installed.read_bytes() == _PI, "upgrade did not restore the shipped seam"
    after = run("hooks", "status", "--harness", "pi")
    assert after.returncode == 0, after.stdout + after.stderr


def test_pi_hooks_dir_outside_the_contract_root_is_refused(cli, tmp_path):
    """`--dir` must never be silently ignored for a HOME-scoped artifact seam:
    the installer writes under `$HOME`, so a `--dir` naming a DIFFERENT
    directory would be inspected (and "repaired") nowhere the user pointed.

    Mutation: drop the `artifact_home` guard and hand the installer the
    process HOME — `--dir <other>` installs into `$HOME` and this REDs."""
    run, _root, home = cli
    elsewhere = tmp_path / "not-the-artifact-root"
    elsewhere.mkdir()

    for sub in ("status", "upgrade"):
        r = run("hooks", sub, "--harness", "pi", "--dir", str(elsewhere))
        assert r.returncode == 1, r.stdout
        assert "is not pi's artifact install root" in r.stderr, r.stderr
        assert "unknown harness" not in (r.stdout + r.stderr), r.stderr

    assert not (home / ".pi" / "agent" / "extensions"
                / capture_install.PI_EXTENSION_NAME).exists(), (
        "a refused --dir still installed into $HOME")


def test_pi_hooks_status_never_recommends_an_upgrade_that_refuses(cli):
    """The hint's invariant, on the surface that now owns the artifact repair:
    a legacy extension already disabled at the backup name makes the installer
    REFUSE, and no finding kind expresses that collision (#3713) — so
    recommending `hooks upgrade` would name a command that cannot run.

    Mutation: drop the `legacy_extension_obstacle` branch in `hooks status` —
    the refusing command is printed and this REDs.  (`doctor`'s peer guard has
    the same mutation test in tests/test_doctor.py, and both consult the ONE
    declaration in `capture_install`.)"""
    run, _root, home = cli
    _stale_pi_seam(home)
    root = capture_install.pi_home(home)
    (root / capture_install.LEGACY_PI_DIRNAME).mkdir()
    (root / capture_install.PI_DISABLED_DIRNAME).mkdir()

    r = run("hooks", "status", "--harness", "pi")

    assert r.returncode == 1, r.stdout
    assert capture_install.PI_DISABLED_DIRNAME in r.stdout, r.stdout
    assert "move one aside" in r.stdout, r.stdout
    assert "hooks upgrade" not in r.stdout, (
        "the hint recommends an upgrade that refuses in this state")
    assert "tortoise install pi" not in r.stdout, (
        "the finding's OWN detail names the installer, which refuses in this "
        "state — the second place a refusing recommendation comes from:\n"
        + r.stdout)


def test_pi_hooks_status_with_a_manual_fix_and_a_collision_names_no_refusing_command(
        cli, tmp_path):
    """The obstacle and MANUAL arms are independent: a manual step does not
    clear the legacy collision, so in their COMBINATION the finding's detail
    still must not be printed raw (it names `tortoise install pi`, which
    refuses).

    Mutation: render the detail whenever `not manual` (the first, incomplete
    fix) — this case prints `tortoise install pi` and REDs.
    """
    run, _root, home = cli
    _stale_pi_seam(home)
    root = capture_install.pi_home(home)
    (root / capture_install.LEGACY_PI_DIRNAME).mkdir()
    (root / capture_install.PI_DISABLED_DIRNAME).mkdir()
    # A MANUAL kind BESIDE the obstacle: a leaf symlink whose target is
    # OUTSIDE `$HOME` is refused by the installer, so the manual arm fires on
    # a target the installer really will not write through.  (`home` is
    # `tmp_path/home`, so `tmp_path` is outside it.)
    outside = tmp_path / "outside.ts"
    outside.write_text("// tortoise-hook-version: 0\n// tortoise session\n",
                       encoding="utf-8")
    installed = root / capture_install.PI_EXTENSION_NAME
    installed.unlink()
    installed.symlink_to(outside)
    refused = install_capture("pi", home=home, dry_run=True)
    assert not refused.ok and "install home" in (refused.error or ""), (
        "the fixture must be a state the installer REFUSES, or the test's "
        f"premise is false: {refused.error!r}")

    r = run("hooks", "status", "--harness", "pi")

    assert r.returncode == 1, r.stdout
    assert "tortoise install pi" not in r.stdout, (
        "a manual step does not clear the legacy collision, so the installer "
        "this names still refuses:\n" + r.stdout)
    assert capture_install.PI_DISABLED_DIRNAME in r.stdout, r.stdout


def test_pi_hooks_status_hides_the_installer_when_a_manual_kind_refuses(cli,
                                                                       tmp_path):
    """The MANUAL arm ALONE also makes the installer refuse: `is_manual_fix`
    is the declared CONSERVATIVE proxy for refusal, so the unconditional
    `reinstall with `tortoise install pi`` in a blocking artifact detail must
    not be printed even with NO legacy collision.

    Mutation: gate the replacement on `obstacle` alone — the blocking
    `stale-artifact` detail is printed beside a manual `symlinked-artifact`
    note, and this REDs.
    """
    run, _root, home = cli
    _stale_pi_seam(home)
    root = capture_install.pi_home(home)
    outside = tmp_path / "outside.ts"
    outside.write_text("// tortoise-hook-version: 0\n// tortoise session\n",
                       encoding="utf-8")
    installed = root / capture_install.PI_EXTENSION_NAME
    installed.unlink()
    installed.symlink_to(outside)
    refused = install_capture("pi", home=home, dry_run=True)
    assert not refused.ok and "install home" in (refused.error or ""), (
        f"the installer must refuse this state: {refused.error!r}")
    # No legacy collision anywhere in the fixture.
    assert capture_install.legacy_extension_obstacle("pi", root) == ""

    r = run("hooks", "status", "--harness", "pi")

    assert r.returncode == 1, r.stdout
    assert "tortoise install pi" not in r.stdout, (
        "the blocking detail's unconditional `reinstall with tortoise install "
        "pi` is refused by the installer for this seam:\n" + r.stdout)
    # The MANUAL finding keeps its own note — it carries the step that
    # unblocks the installer — and the manual hint still fires, so the user is
    # told what blocks the repair.
    assert "re-point or copy it to upgrade" in r.stdout, r.stdout
    assert "manual fix" in r.stdout, r.stdout
    assert "hooks upgrade" not in r.stdout, r.stdout


def test_pi_hooks_status_keeps_a_non_blocking_note_beside_the_collision(cli):
    """`ahead-artifact` is a NOTE (`blocking=False`) that names the installer
    without prescribing it — "`tortoise install pi` would replace it with N".

    It is not the FAIL's repair, and it is the only place the "newer than this
    CLI" observation is rendered, so the row must print it whole even when the
    seam is unrepairable.

    Mutation: match the bare command token instead of
    `hook_install.ARTIFACT_INSTALLER_CLAUSES` — the token now matches, the
    pointer appears in its place and this REDs.
    """
    run, _root, home = cli
    installed = _stale_pi_seam(home)
    # NEWER than whatever this CLI ships: the seam's own generation, ahead of
    # the contract's, which the detector reports as a non-blocking note.
    installed.write_text("// tortoise-hook-version: 9999\n// tortoise session\n",
                         encoding="utf-8")
    root = capture_install.pi_home(home)
    (root / capture_install.LEGACY_PI_DIRNAME).mkdir()
    (root / capture_install.PI_DISABLED_DIRNAME).mkdir()

    r = run("hooks", "status", "--harness", "pi")

    assert "ahead-artifact" in r.stdout, r.stdout
    assert "newer than this CLI" in r.stdout, (
        "the note names the installer without prescribing it, so it must be "
        "printed whole:\n" + r.stdout)
    assert "for the repair path" not in r.stdout, (
        "a non-blocking note is never the FAIL's repair:\n" + r.stdout)


def test_pi_hooks_status_keeps_a_non_blocking_step_that_clears_the_refusal(cli):
    """`symlinked-install` is a NON-blocking note whose detail DOES embed an
    installer clause — "replace it with a real directory, then re-run
    `tortoise install pi`" — so only the `blocking` conjunct keeps it.

    Its first step is the user's and it is the step that clears the refusal, so
    replacing it with the `session verify` pointer deletes the instruction (the
    failure the pointer cannot always recover: `session verify` returns before
    printing a finding when no API key resolves).  A symlinked install ROOT is
    itself a manual kind, so this holds with or without the legacy collision.

    Mutation: drop the manual-kind exemption from
    `_artifact_detail_would_refuse` — this note's clause is then read as a bare
    prescription, the pointer replaces it and this REDs.
    """
    run, _root, home = cli
    real = home / "checkout-extensions"
    real.mkdir(parents=True)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    root = home / ".pi" / "agent" / "extensions"
    root.symlink_to(real)
    (real / capture_install.PI_EXTENSION_NAME).write_text(
        "// tortoise-hook-version: 0\n// tortoise session\n", encoding="utf-8")

    r = run("hooks", "status", "--harness", "pi")

    assert "symlinked-install" in r.stdout, r.stdout
    assert "replace it with a real directory" in r.stdout, (
        "the note's first step is the user's and clears the refusal, so it "
        "must survive:\n" + r.stdout)
    assert "❌ stale-artifact: run `tortoise session verify --harness pi` "
    "for the repair path" in r.stdout, (
        "the BLOCKING finding's command is still withheld:\n" + r.stdout)


def test_a_SHIPPED_generation_is_frozen_and_the_bump_is_why():
    """⛔ THE BUG THIS PR ACTUALLY SHIPPED FIXES: a number that had ALREADY SHIPPED was
    being re-cut in place.

    Generation 33 reached `main` (`da82ece422`, #14423), so `main` ships
    `tortoise-hook-version: 33` with its own bytes. Re-cutting 33 in place on this
    branch therefore produces a DIFFERENT file under the SAME number, and
    `hook_install.detect_artifact_install` reads an install made from `main` as
    `modified-artifact` — a BLOCKING "local edit" accusation against every user who
    installed from main, for a change they never made. The fix is the bump to 34,
    which leaves 33 frozen at main's bytes.

    ⛔ AND NOTHING ELSE IN THIS FILE CATCHES IT (measured, review at `bcb52e1d`):
    reverting the whole fix — both markers back to 33, both pins back to the re-cut
    pair, `_GENERATION_DIGESTS[33]` back to the branch's digest — left
    `306 passed` and `327 pass / 0 fail`, because every other row asserts only that
    the LIVE number and the LIVE digests agree with each other. A self-consistent
    re-cut of a shipped number is exactly the shape that reads green everywhere and
    blocks installs everywhere.

    MUTATION THAT REDS THIS: set `_GENERATION_DIGESTS[33]` (or
    `_READ_SEAM_GENERATION_DIGESTS[33]`) to this branch's digest instead of the
    shipped one, or move either artifact marker back to 33.

    ⛔ AND THE FULL REVERT IS FIVE STEPS COVERING EIGHT LITERAL 34s, MEASURED RATHER THAN
    ENUMERATED BY MEMORY (review at `e1ee7674`): (1) both artifact markers → 33; (2) both `_PINNED_*` pairs → the marker-33
    files' digests; (3) both `_GENERATION_DIGESTS` maps (the two `34:` entries removed, the
    `33:` entries set to those digests); (4) `_EXPECTED_INSTALL_CONTRACT["pi"]` → 33; (5) the
    `== 34` in `test_pi_seam_carries_exactly_one_canonical_marker` → 33. Partial reverts red
    rows that are not this one — 4 failed with only (1)+(2), 3 failed once (3) is added — which
    reads as if this row were not the gate. With all FIVE steps (eight literal `34`s: two
    markers, two pin pairs, two digest maps, `_EXPECTED_INSTALL_CONTRACT`, the marker
    assertion): `306 passed, 1 failed`, and the failure is THIS row. That is the claim the Residuals bullet makes, and it is why the
    enumeration is spelled out instead of summarised.
    """
    # 33 is `main`'s, not this branch's: the markers moved past it and the entry is
    # the digest `main` ships. Both halves are asserted because either one alone is
    # satisfiable by a re-cut that blocks installs.
    assert hook_install.read_hook_version(_PI_SRC) == 52, (
        "the capture artifact must be a NEW generation, because 34..51 already shipped"
    )
    assert hook_install.read_hook_version(_PI_READ_SEAM_SRC) == 52, "the read seam moved with it"
    # ⛔ THE COMPARISON MUST BE AGAINST THE LIVE GENERATION. Comparing two FROZEN
    # entries (34 vs 36, 35 vs 36) is a pin that cannot see this branch's bytes at
    # all: both operands are historical constants, so no re-cut under the live
    # number can ever red it. Retargeted to 38 when the bump landed (#15816).
    assert [g for g, d in _GENERATION_DIGESTS.items() if d == _GENERATION_DIGESTS[52]] == [52], (
        "a generation other than 52 carries this branch's digest, so a shipped "
        "generation has been re-cut: every install made from `main` then grades as a "
        "blocking `modified-artifact` (33 is the case this row was written for)"
    )
    assert [
        g
        for g, d in _READ_SEAM_GENERATION_DIGESTS.items()
        if d == _READ_SEAM_GENERATION_DIGESTS[52]
    ] == [52], (
        "a READ-seam generation other than 52 carries this branch's digest — the "
        "same re-cut on the read half, which blocks installs exactly as the write "
        "half does"
    )
    assert set(_GENERATION_DIGESTS) == set(range(3, 53)), (
        "a shipped WRITE-seam generation is missing from `_GENERATION_DIGESTS` — its "
        "bytes are then unrecorded, so re-cutting that generation is undetectable and "
        f"every install made from `main` grades as modified-artifact: {sorted(_GENERATION_DIGESTS)}"
    )
    assert set(_READ_SEAM_GENERATION_DIGESTS) == set(range(18, 53)), (
        "a shipped READ-seam generation is missing from "
        "`_READ_SEAM_GENERATION_DIGESTS` — same consequence on the read half: "
        f"{sorted(_READ_SEAM_GENERATION_DIGESTS)}"
    )


def test_pi_symlink_refusal_receipt_states_the_seam_it_installed(home):
    """A refusal that is CORRECT must still report what landed.

    The symlinked-``.tortoise-capture.disabled`` refusal fires *after* the seam
    write — that ordering is the PR's safety property — so by the moment it
    returns, the box has gone from ONE producer to TWO. A receipt claiming
    "Nothing was touched" contradicts its own ``actions``/``changed_artifacts``
    in the same object (the report shape #10241 exists to prevent) and hides
    from the operator that capture just doubled (#14342 round 9, finding 2).

    Mutation: restore the "Nothing was touched" sentence, or return before the
    seam write — either REDs (the first on the claim, the second on the actions).
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// legacy producer, checked out elsewhere\n")
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert not res.ok, res.actions
    error = res.error or ""
    assert "SYMLINK" in error, error
    # It says what LANDED: the seam write is in the same receipt...
    assert any("installed" in a for a in res.actions), res.actions
    assert capture_install.PI_EXTENSION_NAME in res.changed_artifacts, (
        f"the seam WAS written, so the receipt must name it: {res.changed_artifacts}")
    assert "WAS installed" in error, (
        f"the refusal must state that the seam landed: {error!r}")
    # ...and it must NOT claim the disk is untouched.
    assert "Nothing was touched" not in error, (
        "the receipt says nothing was touched while its own actions name an install")
    # The one producer it actually made worse is named too, not implied.
    assert "BOTH producers" in error, error
    # And the link it refused to rename is still there, pointing where it did.
    assert disabled.is_symlink(), "the refused retirement still mutated the link"
    assert (target / "index.ts").exists(), "the foreign checkout was edited through the link"


def test_pi_dry_run_refuses_where_the_real_run_refuses(home):
    """A preview must never report a plan the real run REFUSES.

    Shape: the disabled legacy directory declares ``pi.extensions``, which
    ``_retire_pi_entry`` refuses by design (retiring it would mean editing the
    user's manifest). The real run fails; the dry run used to answer ``ok`` with
    a "would retire" line — a dry-run false PASS on precisely the broken-looking
    shape an operator previews *because* it looks broken (#14342 round 9,
    finding 3a).

    Mutation: report the dry-run line without asking ``_retire_pi_entry`` — the
    preview goes green over a run that refuses.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.mkdir(parents=True)
    (disabled / "index.ts").write_text("// legacy producer\n")
    (disabled / "package.json").write_text(
        '{"pi": {"extensions": ["index.ts"]}}\n', encoding="utf-8")

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, (
        "the dry run previewed success for a shape the real run refuses: "
        f"{dry.actions}")
    assert "package.json" in (dry.error or ""), dry.error
    # A refused preview still touches nothing.
    assert (disabled / "index.ts").exists()
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists(), (
        "a dry run wrote the seam")

    real = install_capture("pi", home=home)
    assert not real.ok
    assert "package.json" in (real.error or ""), real.error


def test_pi_dry_run_names_the_second_producer_entry_point_when_it_is_a_directory(
        home):
    """For a DIRECTORY producer the real run retires the entry point IN PLACE and
    never creates ``reflect-hook.ts.disabled``.

    The dry run named that rename anyway, and omitted the step that actually
    stops the producer — the mirror image of round 8's finding, still wrong in
    both directions (#14342 round 9, finding 3b).

    Mutation: word the dry-run line as a bare rename for every shape — the plan
    then names a path the real run never creates.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// live producer\n")

    dry = install_capture("pi", home=home, dry_run=True)

    assert dry.ok, dry.error
    line = " ".join(dry.actions)
    assert "entry point inside" in line, (
        f"the plan must name the in-place retirement: {dry.actions}")
    assert "reflect-hook.ts →" not in line, (
        f"the plan named a rename the real run never performs: {dry.actions}")
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists()

    real = install_capture("pi", home=home)
    assert real.ok, real.error
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists(), (
        "the real run created the name the directory shape never uses")
    assert (producer / "index.ts.disabled").exists()


def test_pi_dry_run_refuses_the_legacy_directory_shape_the_real_run_refuses(home):
    """The preview must evaluate the refusal against the path the REAL run
    retires from.

    On the FRESH legacy-directory shape the real run renames
    ``tortoise-capture/`` aside and then retires the entry point INSIDE it. The
    dry run asked about ``.tortoise-capture.disabled`` — a path that does not
    exist while the rename is only planned — so every branch fell through and
    the preview answered "no refusal" for a shape the real run refuses, after
    mutating (#14342 round 10, finding 1). The rename preserves the directory's
    contents, so the source answers every refusal the destination would.

    Mutation: ask about ``legacy_disabled`` under ``--dry-run`` — the preview
    goes green and the real run renames, refuses, and leaves two producers.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// legacy producer\n")
    (legacy / "package.json").write_text(
        '{"pi": {"extensions": ["index.ts"]}}\n', encoding="utf-8")

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, (
        f"the dry run previewed success for a shape the real run refuses: {dry.actions}")
    assert "package.json" in (dry.error or ""), dry.error
    assert not (ext_dir / capture_install.PI_DISABLED_DIRNAME).exists(), (
        "a dry run renamed the legacy directory")

    real = install_capture("pi", home=home)
    assert not real.ok
    assert "package.json" in (real.error or ""), real.error


def test_pi_dry_run_refuses_a_preserved_entry_on_the_legacy_directory_shape(home):
    """The sibling refusal on the same path: a preserved ``index.ts.disabled``
    already inside the legacy directory. The real run renames first and then
    refuses (`Path.rename` must not overwrite preserved bytes); the preview must
    say so instead of planning a retirement that cannot happen.

    Mutation: as above — the preview omits the refusal (#14342 round 10,
    finding 1).
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    legacy.mkdir(parents=True)
    (legacy / "index.ts").write_text("// legacy producer\n")
    (legacy / "index.ts.disabled").write_text("// PRESERVED\n")

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, (
        f"the dry run previewed success for a shape the real run refuses: {dry.actions}")
    assert "already exists" in (dry.error or ""), dry.error
    # The receipt is a PREVIEW: subjunctive, no claim of a write, and it names
    # the path it actually evaluated (the source — the destination does not
    # exist yet) so the operator is not told to move a directory that is not
    # there (#14342 round 11, finding 2).
    error = dry.error or ""
    assert "Nothing was written" in error, error
    assert str(legacy) in error, error
    assert str(ext_dir / capture_install.PI_DISABLED_DIRNAME) not in error, error
    assert dry.changed_artifacts == (), dry.changed_artifacts
    assert (legacy / "index.ts").exists(), "a dry run retired the entry point"
    assert (legacy / "index.ts.disabled").read_text() == "// PRESERVED\n"


def test_pi_dry_run_refuses_a_symlinked_second_producer_that_still_loads(home):
    """A second producer that is a SYMLINK to a loadable directory is refused by
    the real run — after renaming the link, which still resolves. The dry run
    previewed ``ok`` because it modelled only ``_retire_pi_entry``'s refusal and
    not the post-mutation assertion (#14342 round 10, finding 2).

    Mutation: drop the symlink-to-directory arm — the preview reports a shape
    as fine that the real run refuses.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// live producer\n")
    active = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    active.symlink_to(target, target_is_directory=True)

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, (
        f"the dry run previewed success for a shape the real run refuses: {dry.actions}")
    assert "SYMLINK" in (dry.error or ""), dry.error
    assert "nothing was written" in (dry.error or "").lower(), dry.error
    assert active.is_symlink(), "a dry run renamed the producer"
    assert not (ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME).exists()


def test_pi_second_producer_refusals_do_not_claim_the_disk_is_untouched(home):
    """Every refusal that runs AFTER the seam write carries the install in the
    same receipt, so none of them may say the disk was not touched.

    Round 9 reworded one arm; its two siblings kept asserting "Nothing was
    touched" beside ``actions=('installed …')`` and
    ``changed_artifacts=('tortoise-capture.ts',)`` — the #10241 report shape
    (#14342 round 10, finding 3).

    Mutation: restore "Nothing was touched." in either arm — this row REDs on
    the claim while the action set still shows the install.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// live producer\n")
    # `retired` is a symlink to a loadable directory: the stickiest refusal.
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(target, target_is_directory=True)

    res = install_capture("pi", home=home)

    assert not res.ok, res.actions
    error = res.error or ""
    assert "Nothing was touched" not in error, (
        f"the receipt claims an untouched disk beside its own actions: {error!r}")
    assert any("installed" in a for a in res.actions), res.actions
    assert capture_install.PI_EXTENSION_NAME in res.changed_artifacts
    assert "is in place" in error, (
        f"the refusal must state that the seam landed: {error!r}")


def test_pi_dry_run_receipt_does_not_claim_a_write(home):
    """The legacy-symlink refusal is reached under ``--dry-run`` too (it is
    evaluated before the dry-run branch), and it used to say the seam "WAS
    installed" on a run that wrote nothing — the same false-report class as
    round 9's finding, one branch over (#14342 round 10, finding 4).

    Mutation: use the past-tense sentence unconditionally — this row REDs.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "tortoise-capture"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// legacy producer\n")
    legacy = ext_dir / capture_install.LEGACY_PI_DIRNAME
    legacy.symlink_to(target, target_is_directory=True)
    disabled = ext_dir / capture_install.PI_DISABLED_DIRNAME
    disabled.symlink_to(target, target_is_directory=True)

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, dry.actions
    error = dry.error or ""
    assert "WOULD be installed" in error, error
    assert "WAS installed" not in error, (
        f"a dry run claimed the seam landed: {error!r}")
    assert "WOULD stay registered" in error, (
        f"a dry run described a disk it never touched: {error!r}")
    assert "producers stay registered" not in error, error
    assert dry.changed_artifacts == (), dry.changed_artifacts
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists(), (
        "a dry run wrote the seam")


def test_pi_dry_run_second_producer_refusal_is_subjunctive(home):
    """The preview-only refusal arm must not read as the past-tense receipt.

    `_disable_pi_second_producer`'s `planned` arm runs ONLY under `--dry-run`,
    yet it used the real run's sentence ("the capture seam is installed … TWO
    producers ARE registered") on an install that wrote nothing
    (#14342 round 11, finding 1).

    Mutation: use the real-run sentence in that arm — this row REDs on both
    claims while `changed_artifacts` stays empty.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    producer = ext_dir / capture_install.PI_SECOND_PRODUCER_NAME
    producer.mkdir(parents=True)
    (producer / "index.ts").write_text("// live producer\n")
    # `_retire_pi_entry` refuses this shape: the preserved entry already exists.
    (producer / "index.ts.disabled").write_text("// PRESERVED\n")

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, dry.actions
    error = dry.error or ""
    assert "WOULD be in place" in error, error
    assert "capture seam is installed" not in error, (
        f"a dry run used the real-run receipt: {error!r}")
    assert "would stay registered" in error, error
    assert dry.changed_artifacts == (), dry.changed_artifacts
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists()


def test_pi_dry_run_retired_name_refusal_speaks_in_the_subjunctive(home):
    """The retired-name-still-loadable refusal is reachable under `--dry-run`,
    and its consequence clause used to be past tense on a run that wrote
    nothing — "both producers stay registered" beside a `seam_state` that says
    they merely WOULD be (#14342 round 12).

    Mutation: drop the `_both_producers_clause(dry_run=...)` call at this arm —
    this row REDs while `changed_artifacts` stays empty.
    """
    ext_dir = home / ".pi" / "agent" / "extensions"
    ext_dir.mkdir(parents=True)
    target = home / "checkout" / "reflect-hook"
    target.mkdir(parents=True)
    (target / "index.ts").write_text("// live producer\n")
    retired = ext_dir / capture_install.PI_SECOND_PRODUCER_DISABLED_NAME
    retired.symlink_to(target, target_is_directory=True)

    dry = install_capture("pi", home=home, dry_run=True)

    assert not dry.ok, dry.actions
    error = dry.error or ""
    assert "WOULD stay registered" in error, error
    assert "producers stay registered" not in error, (
        f"the preview described an untouched disk in the past tense: {error!r}")
    assert dry.changed_artifacts == (), dry.changed_artifacts
    assert not (ext_dir / capture_install.PI_EXTENSION_NAME).exists()
