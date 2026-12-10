"""#14907 stage 5 — `tortoise record on|off --harness <h>`.

The Settings → Memory sources rows promise, in a copied sentence, that
`tortoise record off --harness <h>` stops recording on THAT machine and leaves
the MCP connection in place. Every test here drives the REAL library call or the
REAL CLI and asserts the **resolved outcome on disk** — file bytes, the merged
registration, exit code, stdout — never source text.

The property that matters most is the inverse one: a removal that leaves a live
recorder is WORSE than none, because the user was told recording stopped. So the
round trip is asserted per harness (install → remove → the seam is gone AND the
registration is gone), and the guards (a foreign artifact is never deleted, a
foreign hook in the same event survives) are asserted where they are.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tortoise import capture_install
from tortoise.capture_install import install_capture, remove_capture

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "tortoise" / "claude-hooks"
_PY = sys.executable
_END = (_HOOKS_DIR / "session-end.sh").read_bytes()


def _run(argv, env, cwd, timeout=180):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        env=env, cwd=str(cwd), capture_output=True, text=True,
        timeout=timeout,
    )


@pytest.fixture
def home(tmp_path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


@pytest.fixture
def cli(tmp_path, home, root):
    env = {
        **os.environ,
        "HOME": str(home),
        # Hermetic: an ambient CODEX_HOME would send the codex half into the
        # REAL ~/.codex. Empty ⇒ ~/.codex under the temp HOME.
        "CODEX_HOME": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    # A capture opt-in in the ambient environment would flip the printed
    # guidance, so the consent matrix below owns that variable.
    env.pop("TORTOISE_CAPTURE", None)
    return (lambda *argv: _run(argv, env, root)), env


def _settings(root: Path) -> dict:
    return json.loads((root / ".claude" / "settings.json").read_text())


# ── the round trip: install → remove ────────────────────────────────────


def test_claude_round_trip_removes_scripts_and_registrations(root):
    """Mutation: remove only the scripts (the registration survives and Claude
    Code executes a missing hook at every session end) — or only the
    registrations (an orphan script whose recorder is still on disk)."""
    assert install_capture("claude", root=root).ok
    hooks_dir = root / ".claude" / "hooks"
    assert (hooks_dir / "session-end.sh").is_file()
    events = _settings(root)["hooks"]
    assert all(events.get(e) for e in ("SessionStart", "SessionEnd",
                                      "UserPromptSubmit"))

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    assert res.changed is True
    assert not (hooks_dir / "session-end.sh").exists()
    assert not (hooks_dir / "session-start.sh").exists()
    assert not (hooks_dir / "session-turn.sh").exists()
    # Every event we registered under is gone (we emptied it), and the file
    # itself survives — removing a recorder is not deleting a user's settings.
    assert _settings(root).get("hooks", {}).get("SessionEnd") is None
    assert (root / ".claude" / "settings.json").is_file()


def test_claude_round_trip_is_idempotent_in_both_directions(root):
    """Mutation: report `changed=True` when there was nothing to remove (the
    user is told something stopped that was never running)."""
    assert install_capture("claude", root=root).ok
    assert remove_capture("claude", root=root).changed is True
    again = remove_capture("claude", root=root)
    assert again.ok and again.changed is False
    assert again.actions == ()
    # And re-installing after a removal restores the seam (the verb is a
    # toggle, not a one-way door).
    back = install_capture("claude", root=root)
    assert back.ok and back.changed is True
    assert (root / ".claude" / "hooks" / "session-end.sh").is_file()


def test_claude_removal_keeps_a_foreign_hook_in_the_same_event(root):
    """Mutation: treat any entry under SessionEnd as ours and drop the whole
    event list — which silently deletes somebody else's hook."""
    foreign = {"matcher": "", "hooks": [
        {"type": "command", "command": "/opt/other/notify.sh"}]}
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"SessionEnd": [foreign]}, "model": "opus"}))
    assert install_capture("claude", root=root).ok

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    doc = _settings(root)
    assert doc["model"] == "opus", "unrelated settings must survive"
    assert doc["hooks"]["SessionEnd"] == [foreign], (
        "the foreign hook must survive byte-identically")
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists()


def test_claude_removal_keeps_a_foreign_sibling_inside_OUR_entry(root):
    """Mutation: drop the matcher ENTRY when it holds our command, taking a
    co-registered foreign handler with it (#3700's row is about the same
    'is this ours' question)."""
    shared = {"matcher": "", "hooks": [
        {"type": "command", "command": "/opt/other/notify.sh"}]}
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"SessionEnd": [shared]}}))
    assert install_capture("claude", root=root).ok
    # The installer appended a second entry; make the FIRST one carry both.
    doc = _settings(root)
    ours = next(e for e in doc["hooks"]["SessionEnd"]
                if "session-end.sh" in json.dumps(e))
    doc["hooks"]["SessionEnd"] = [{"matcher": "", "hooks": [
        {"type": "command", "command": "/opt/other/notify.sh"},
        *ours["hooks"],
    ]}]
    (root / ".claude" / "settings.json").write_text(json.dumps(doc))

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    entries = _settings(root)["hooks"]["SessionEnd"]
    flat = json.dumps(entries)
    assert "session-end.sh" not in flat, "our handler must be gone"
    assert "/opt/other/notify.sh" in flat, "the foreign sibling must survive"


def test_claude_removal_refuses_to_delete_a_foreign_script(root):
    """Mutation: unlink whatever sits at the script path. A user's own
    `session-end.sh` is not ours to delete."""
    hooks_dir = root / ".claude" / "hooks"
    assert install_capture("claude", root=root).ok
    foreign = hooks_dir / "session-end.sh"
    # Now make it foreign (an edited file that no longer looks like ours).
    foreign.write_text("#!/bin/sh\necho something else entirely\n")

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    assert foreign.exists(), "a foreign artifact is never deleted"
    assert any("left" in a and "in place" in a for a in res.actions), (
        "the run must SAY it left the file, not report a clean removal")


def test_claude_removal_unlinks_a_symlink_without_touching_its_target(root):
    """Mutation: `Path.unlink()` on the resolved target (a dev checkout's
    script vanishes)."""
    target = root / "checkout" / "session-end.sh"
    target.parent.mkdir(parents=True)
    target.write_bytes(_END)
    assert install_capture("claude", root=root).ok
    link = root / ".claude" / "hooks" / "session-end.sh"
    link.unlink()
    link.symlink_to(target)

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    assert not link.exists() and not link.is_symlink()
    assert target.is_file(), "the file the link pointed at is not ours"


def test_claude_removal_dry_run_changes_nothing(root):
    """Mutation: honour `--dry-run` only for the settings write."""
    assert install_capture("claude", root=root).ok
    before = sorted(p.name for p in (root / ".claude" / "hooks").iterdir())
    res = remove_capture("claude", root=root, dry_run=True)
    assert res.ok and res.changed is True
    assert sorted(p.name for p in (root / ".claude" / "hooks").iterdir()) == before
    assert _settings(root)["hooks"].get("SessionEnd"), "no registration removed"
    assert all(a.startswith("[dry-run]") for a in res.actions if "left" not in a)


def test_claude_removal_refuses_to_touch_unparsable_settings(root):
    """Mutation: fail open on a broken settings.json and delete the scripts
    anyway — leaving the registration pointing at nothing."""
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text("{not json")
    (root / ".claude" / "hooks").mkdir()
    (root / ".claude" / "hooks" / "session-end.sh").write_bytes(_END)
    res = remove_capture("claude", root=root)
    assert not res.ok
    assert "Refusing" in res.error
    assert (root / ".claude" / "hooks" / "session-end.sh").exists()


def test_removal_leaves_a_foreign_script_when_the_shipped_copy_is_unreadable(
        root, monkeypatch):
    """Mutation: gate the ownership sniff on `shipped is not None` — with the
    shipped artifact unreadable (a broken package, no checkout) the guard
    vanishes and a wholly foreign file is DELETED (measured: the first cut did
    exactly that)."""
    hooks_dir = root / ".claude" / "hooks"
    assert install_capture("claude", root=root).ok
    foreign = hooks_dir / "session-end.sh"
    foreign.write_text("#!/bin/sh\necho my OWN hook, not tortoise at all\n")

    # Simulate a package whose shipped artifact cannot be read.
    real_is_file = Path.is_file

    def _no_source(self):
        if self.name == "session-end.sh" and "claude-hooks" in str(self):
            return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", _no_source)
    res = remove_capture("claude", root=root)
    monkeypatch.undo()
    assert res.ok, res.error
    assert foreign.exists(), "an unreadable SHIPPED copy is not ownership"


def test_removal_refuses_a_symlinked_config_dir_like_the_installer_does(tmp_path):
    """Mutation: skip `_symlink_escape` on the delete path — measured, a
    project-scoped `record off` then deleted ANOTHER installation's scripts and
    rewrote ITS settings.json through `proj/.claude -> ~/dotfiles/.claude`, while
    `install_capture` refuses exactly that target."""
    elsewhere = tmp_path / "shared" / ".claude"
    elsewhere.mkdir(parents=True)
    settings = {"hooks": {"SessionEnd": [{"matcher": "", "hooks": [
        {"type": "command", "command": ".claude/hooks/session-end.sh",
         "timeout": 60}]}]}}
    (elsewhere / "settings.json").write_text(json.dumps(settings))
    (elsewhere / "hooks").mkdir()
    (elsewhere / "hooks" / "session-end.sh").write_bytes(_END)
    before_settings = (elsewhere / "settings.json").read_bytes()

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".claude").symlink_to(elsewhere)

    # the installer refuses this target…
    assert not install_capture("claude", root=proj).ok
    # …so the removal must refuse it too, and touch nothing.
    res = remove_capture("claude", root=proj)
    assert not res.ok, "a symlinked config dir must be refused"
    assert "Refusing" in res.error
    assert (elsewhere / "hooks" / "session-end.sh").exists(), (
        "the other installation's script survived")
    assert (elsewhere / "settings.json").read_bytes() == before_settings


def test_pi_removal_unlinks_an_in_root_symlink_and_keeps_its_target(home):
    """The artifact seam's version of the symlink rule: an IN-ROOT leaf symlink is
    unlinked (the link, not the file it points at), which is what
    `_symlink_escape` permits and what `_atomic_bytes` does on the install side.
    Mutation: unlink the RESOLVED path — a dev checkout's extension vanishes."""
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "capture.ts"
    target.write_text("// somebody else's extension\n")
    ext = home / ".pi" / "agent" / "extensions"
    ext.mkdir(parents=True)
    link = ext / capture_install.PI_EXTENSION_NAME
    link.symlink_to(target)

    res = remove_capture("pi", home=home)
    assert res.ok, res.error
    assert not link.is_symlink(), "the link is gone"
    assert target.exists(), "the file it pointed at is not ours to delete"
    assert any("pointed at is untouched" in a for a in res.actions), res.actions


def test_removal_backs_up_a_locally_edited_tortoise_hook(root):
    """Mutation: unlink a differing Tortoise artifact outright — the installer
    treats the same file as USER WORK and preserves it as `<name>.bak`, so a
    delete without a backup would be the only verb in the module that destroys
    it irrecoverably (review round 5, P2)."""
    assert install_capture("claude", root=root).ok
    hook = root / ".claude" / "hooks" / "session-end.sh"
    edited = hook.read_bytes() + b"\n# my local edit\n"
    hook.write_bytes(edited)

    res = remove_capture("claude", root=root)
    assert res.ok, res.error
    assert not hook.exists()
    backup = root / ".claude" / "hooks" / "session-end.sh.bak"
    assert backup.is_file(), res.actions
    assert backup.read_bytes() == edited, "the backup is the USER's bytes"
    assert any(a.startswith("backed up ") for a in res.actions), res.actions


def test_cli_on_for_codex_prints_the_trust_requirement_not_a_recording_claim(cli):
    """Mutation: print "codex now records" — Codex refuses to RUN an untrusted
    hook, so on a fresh machine that sentence is false until the user trusts it
    (review round 5, P1). `tortoise install codex` has always said so; the newer
    verb must read the SAME paragraph."""
    run, _env = cli
    res = run("record", "on", "--harness", "codex")
    assert res.returncode == 0, res.stderr
    assert "Codex runs a hook only after you TRUST it." in res.stdout
    assert "$CODEX_HOME/hooks.json" in res.stdout
    assert "now records Tortoise sessions" not in res.stdout, (
        "the hook will not run until it is trusted")


def test_cli_on_for_cursor_names_the_ide_only_limitation(cli):
    """Mutation: claim cursor records, full stop — its seam is IDE-only, so a
    hosted cloud-agent session is not captured (the `install` verb discloses it)."""
    run, _env = cli
    res = run("record", "on", "--harness", "cursor")
    assert res.returncode == 0, res.stderr
    assert "IDE-only" in res.stdout


def test_injection_clause_needs_the_injection_artifact_to_have_been_removed(
        cli, home):
    """Mutation: gate the clause on `changed` (a union) — a Cursor install
    predating the injection half removes only the capture script, and the run then
    announces the loss of an injection that was never installed (round 5, P2)."""
    run, _env = cli
    # A pre-#8110 Cursor install: the capture half only.
    hooks = home / ".cursor" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "tortoise-session-end.sh").write_bytes(
        (_REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh").read_bytes())
    (home / ".cursor" / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionEnd": [{"command": str(hooks / "tortoise-session-end.sh")}]},
    }))

    off = run("record", "off", "--harness", "cursor")
    assert off.returncode == 0, off.stderr
    assert "no longer records" in off.stdout
    assert "INJECTION" not in off.stdout, (
        "there was no injection half on this box to remove")


def test_cli_no_op_does_not_claim_a_live_mcp_connection(cli, home):
    """Mutation: print "still reaches Tortoise memory" on a run that inspected no
    MCP config at all (review round 4, P2)."""
    run, _env = cli
    off = run("record", "off", "--harness", "codex")
    assert off.returncode == 0, off.stderr
    assert "nothing to stop" in off.stdout
    # …and the root it names is the one it READ: a resolved path, never an
    # unexpanded `$CODEX_HOME` (which, unset, names /hooks.json — a path that was
    # never examined). Final review, P2.
    assert str(home / ".codex" / "hooks.json") in off.stdout, off.stdout
    assert "$CODEX_HOME/" not in off.stdout
    assert "The MCP connection was not touched." in off.stdout
    # …and it RECONCILES the dashboard: Settings renders `Recording` from a PAST
    # receipt this local verb cannot clear, so the sentence must be on THIS path
    # (a review found the comment claiming it while the verb printed nothing).
    assert "keeps showing the last session the server saw" in off.stdout
    assert "made no API call" in off.stdout
    assert "still reaches Tortoise memory" not in off.stdout, (
        "an absence of a recorder says nothing about the MCP config")


def test_removal_names_only_the_events_it_actually_removed(home):
    """Mutation: join EVERY event in the layout into the action line — a Cursor
    install predating the injection half is then told its sessionStart
    registration was removed too (review round 6, P2)."""
    hooks = home / ".cursor" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "tortoise-session-end.sh").write_bytes(
        (_REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh").read_bytes())
    reg = home / ".cursor" / "hooks.json"
    reg.write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionEnd": [{"command": str(hooks / "tortoise-session-end.sh")}]},
    }))

    res = remove_capture("cursor", home=home)
    assert res.ok, res.error
    names = [a for a in res.actions if "hook registrations from" in a]
    assert names, res.actions
    assert "sessionEnd" in names[0]
    assert "sessionStart" not in names[0], (
        "no sessionStart registration existed on this box")


def test_an_unreadable_settings_shape_is_refused_before_any_script_is_deleted(root):
    """Mutation: skip an unreadable `hooks` shape silently and delete the scripts
    anyway — the registration then points at a deleted file on every session
    (review round 6, P2). The installer refuses the same document loudly."""
    assert install_capture("claude", root=root).ok
    settings = root / ".claude" / "settings.json"
    doc = json.loads(settings.read_text())
    doc["hooks"]["SessionEnd"] = {"type": "command", "command": ".claude/hooks/session-end.sh"}
    settings.write_text(json.dumps(doc))
    before = settings.read_bytes()

    res = remove_capture("claude", root=root)
    assert not res.ok, "an unreadable event shape must be refused"
    assert "Refusing" in res.error
    assert "Merge manually" in res.error
    assert settings.read_bytes() == before, "nothing written"
    assert (root / ".claude" / "hooks" / "session-end.sh").exists(), (
        "no script deleted behind a registration this verb could not remove")


def test_pi_removal_reports_the_artifact_it_removed(home):
    """Mutation: leave `changed_artifacts` empty for the artifact seam — a caller
    asking "did THIS artifact go?" (the field's own purpose, #11584) gets the
    wrong answer for the one seam with two artifacts (review round 6, P2)."""
    assert install_capture("pi", home=home).ok
    res = remove_capture("pi", home=home)
    assert res.ok, res.error
    assert res.changed_artifacts == (capture_install.PI_EXTENSION_NAME,), res.changed_artifacts
    # …and a dry run reports nothing, by the same contract as the install side.
    assert install_capture("pi", home=home).ok
    dry = remove_capture("pi", home=home, dry_run=True)
    assert dry.changed_artifacts == ()


# ── HOME-scoped seams (codex / cursor) ─────────────────────────────────


def test_codex_round_trip_removes_the_home_registration(home):
    """Mutation: resolve `root` from the cwd for a HOME-scoped harness, so the
    removal inspects a path Codex never reads and reports success."""
    assert install_capture("codex", home=home).ok
    hooks = home / ".codex" / "hooks.json"
    assert "tortoise-session-end.sh" in hooks.read_text()

    res = remove_capture("codex", home=home)
    assert res.ok, res.error
    assert res.changed is True
    assert not (home / ".codex" / "hooks" / "tortoise-session-end.sh").exists()
    doc = json.loads(hooks.read_text())
    assert json.dumps(doc).find("tortoise-session-end.sh") == -1


def test_cursor_round_trip_drops_the_flat_entries(home):
    """Mutation: read Cursor's FLAT entries with the nested reader, so nothing
    is classified as ours and the removal reports a clean no-op over a live
    recorder (#3819's shape)."""
    assert install_capture("cursor", home=home).ok
    reg = home / ".cursor" / "hooks.json"
    doc = json.loads(reg.read_text())
    assert doc["hooks"].get("sessionEnd") and doc["hooks"].get("sessionStart")

    res = remove_capture("cursor", home=home)
    assert res.ok, res.error
    assert res.changed is True
    doc = json.loads(reg.read_text())
    assert not doc["hooks"].get("sessionEnd"), "the flat capture entry survives"
    assert not doc["hooks"].get("sessionStart"), "the flat start entry survives"
    assert not (home / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    # Cursor rejects the WHOLE file on a bad version key, so the key we set
    # stays (removing a recorder must not invalidate the user's config).
    assert doc["version"] == 1


# ── Pi ─────────────────────────────────────────────────────────────────


def test_pi_removal_deletes_the_capture_extension_only(home):
    """Mutation: delete the extensions DIRECTORY (or the read seam with it) —
    a recorder stop that silently removes per-turn memory injection."""
    assert install_capture("pi", home=home).ok
    ext = home / ".pi" / "agent" / "extensions"
    assert (ext / capture_install.PI_EXTENSION_NAME).is_file()
    read_seam = ext / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert read_seam.is_file()

    res = remove_capture("pi", home=home)
    assert res.ok, res.error
    assert res.changed is True
    assert not (ext / capture_install.PI_EXTENSION_NAME).exists()
    assert read_seam.is_file(), "the read seam is a different capability"


def test_pi_removal_is_a_clean_no_op_on_a_clean_machine(home):
    """Mutation: report `changed=True` with empty actions."""
    res = remove_capture("pi", home=home)
    assert res.ok and res.changed is False


# ── refusals ───────────────────────────────────────────────────────────


def test_openclaw_is_refused_with_its_own_stop_path(home):
    """Mutation: silently no-op for a seam this verb cannot stop, so a user
    asking to stop OpenClaw recording believes it stopped."""
    res = remove_capture("openclaw", home=home)
    assert not res.ok
    assert "openclaw plugins uninstall tortoise" in res.error


def test_a_harness_with_no_recorder_is_refused(home):
    """Mutation: accept `--harness chatgpt` and invent a removal."""
    for h in ("chatgpt", "claude-web", "claude-desktop"):
        res = remove_capture(h, home=home)
        assert not res.ok, h
        assert "no recorder" in res.error
        assert "nothing to stop" in res.error


def test_codex_desktop_is_pointed_at_the_codex_seam_not_told_nothing_records(home):
    """`codexDesktop` is a wizard LEAF whose recorder IS the codex seam
    (`HARNESS_RECORDER`), so "nothing records from this harness" would be false
    on exactly the machines that do record through it. Mutation: fold it into the
    generic arm (the first cut did)."""
    res = remove_capture("codexDesktop", home=home)
    assert not res.ok
    assert "tortoise record off --harness codex" in res.error
    assert "nothing to stop" not in res.error


# ── the CLI ────────────────────────────────────────────────────────────


def test_cli_off_then_on_round_trip(cli):
    """Mutation: wire the verb to a library call that ignores `state`."""
    run, _env = cli
    # ⛔ With the consent gate CLOSED `record on` must NOT say "now records":
    # the recorder is installed, but nothing is filed until the machine opts in.
    # (Measured contradiction in the first cut: one output said both things.)
    on = run("record", "on", "--harness", "claude")
    assert on.returncode == 0, on.stderr
    assert "now records Tortoise sessions on this machine" not in on.stdout, (
        "the recorder is installed but the per-machine opt-in is closed — the "
        "verb must not claim recording")
    assert "recorder is installed on this machine" in on.stdout
    assert "TORTOISE_CAPTURE=1" in on.stdout

    off = run("record", "off", "--harness", "claude")
    assert off.returncode == 0, off.stderr
    # Claude's seam is PROJECT-scoped, so the sentence names the directory and
    # says other checkouts keep their own recorder — "on this machine" was an
    # absence claimed from one directory (review round 4, P2).
    assert "no longer records Tortoise sessions in " in off.stdout
    assert "other checkouts keep their own recorder" in off.stdout
    assert "The MCP connection was not touched." in off.stdout
    # …and NOTHING about reachability: this verb never reads an MCP config, so
    # it cannot know whether the harness reaches Tortoise (final review, P2).
    assert "still reaches Tortoise memory" not in off.stdout
    # The Organization switch is a DIFFERENT action and must be named as such.
    assert "Settings → Memory sources" in off.stdout


def test_cli_off_is_a_no_op_the_second_time(cli, root):
    run, _env = cli
    assert run("record", "off", "--harness", "claude").returncode == 0
    second = run("record", "off", "--harness", "claude")
    assert second.returncode == 0
    assert "nothing to stop" in second.stdout
    # AN ABSENCE IS NOT A VERDICT: the verb read ONE root, and it must say so
    # rather than claim the whole machine has no recorder (Claude's seam is
    # project-scoped, so another checkout may hold one).
    assert str(root.resolve()) in second.stdout, (
        "the no-op sentence must name the root it inspected")
    # (A negative assertion on "this machine has no" lived here and was DELETED:
    # that string exists nowhere in the codebase, so it could never fail — the
    # vacuity this PR's own e2e diff calls out.)


def test_cli_on_claims_recording_only_when_the_opt_in_is_present(cli):
    """With the opt-in present the verb may MAKE the recording claim; pi's
    extension install IS its opt-in, so it claims it with no opt-in line at
    all (printing `export TORTOISE_CAPTURE=1` there would be an instruction the
    product does not need — the same defect class in reverse)."""
    run, env = cli
    res = run("record", "on", "--harness", "pi")
    assert res.returncode == 0, res.stderr
    assert "now records Tortoise sessions on this machine" in res.stdout
    assert "TORTOISE_CAPTURE" not in res.stdout

    opted_in = _run(("record", "on", "--harness", "claude"),
                    {**env, "TORTOISE_CAPTURE": "1"}, Path(env["HOME"]))
    assert opted_in.returncode == 0, opted_in.stderr
    assert "now records Tortoise sessions in " in opted_in.stdout


def test_cli_on_reports_the_opt_in_as_present_when_the_shell_has_it(cli):
    """Mutation: print the export instruction unconditionally, so a machine
    that already opted in is told it has not."""
    _run_unused, env = cli
    env2 = {**env, "TORTOISE_CAPTURE": "1"}
    res = _run(("record", "on", "--harness", "claude"), env2, Path(env["HOME"]))
    assert res.returncode == 0, res.stderr
    assert "This shell has the capture opt-in" in res.stdout


def test_cli_dry_run_writes_nothing_and_claims_nothing(cli, root):
    """Mutation: key the outcome sentence off `changed`, which keeps its
    would-change meaning under `--dry-run` (`InstallResult`'s contract) — the
    verb then reports a write that did not happen."""
    run, _env = cli
    res = run("record", "on", "--harness", "claude", "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "[dry-run]" in res.stdout
    assert "nothing was changed" in res.stdout
    assert "now records" not in res.stdout
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists()
    # and the same for the destructive direction
    assert run("record", "on", "--harness", "claude").returncode == 0
    off = run("record", "off", "--harness", "claude", "--dry-run")
    assert off.returncode == 0, off.stderr
    assert "no longer records" not in off.stdout
    assert (root / ".claude" / "hooks" / "session-end.sh").exists()


def test_cli_refusal_exits_nonzero_with_the_reason(cli, root):
    """Mutation: exit 0 on a refused removal (the caller concludes the
    recorder stopped)."""
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text("{broken")
    run, _env = cli
    res = run("record", "off", "--harness", "claude")
    assert res.returncode == 1
    assert "record off FAILED for claude" in res.stderr


def test_cli_rejects_an_unknown_harness(cli):
    """The parser's choices are the set the library can actually act on — a
    harness accepted here but refused by `remove_capture` reads as a bug.

    ⛔ THE CLI CALL IS THE TEST. This used to assert only the three module
    constants below, which is unfalsifiable against the parser: adding `"cline"`
    to `--harness`'s `choices` left every assertion green while producing exactly
    the bug the docstring names. It now drives the real process in both
    directions — rejected for a name outside the set, ACCEPTED for every name
    inside it — so the parser and `RECORD_SEAMS` are pinned to each other by
    behaviour rather than by a literal retyped here.
    """
    run, _env = cli
    bad = run("record", "on", "--harness", "cline")
    assert bad.returncode != 0, "an unknown harness must not be accepted"
    assert "cline" in bad.stderr and "invalid choice" in bad.stderr, bad.stderr
    # ⛔ BOTH DIRECTIONS, DERIVED — NOT ONE NAMED OUTSIDER. Rejecting only
    # `cline` pinned "choices ⊇ RECORD_SEAMS" and nothing else: round 2 measured
    # that adding `devin` to the parser left 40/40 green and made `record on`
    # FAIL at runtime ("no capture seam"), and adding `openclaw` left 40/40 green
    # while the verb STARTED a recorder the spec deliberately does not offer. So
    # the outsider set is derived from the library: every seam that is NOT
    # recordable must be refused by the parser, plus a token outside every table.
    for harness in sorted(set(capture_install.CAPTURE_SEAM) - set(capture_install.RECORD_SEAMS)):
        res = run("record", "on", "--harness", harness, "--dry-run")
        assert res.returncode != 0, (
            f"{harness} has a capture seam but no recorder — the verb must refuse it, "
            f"not accept it and then fail (or worse, install it)")
    # ⛔ THE ACCEPTED SET IS THE LIBRARY'S SET, BY INTROSPECTION — the derived loop
    # above cannot see a name that is in NEITHER table. `CAPTURE_SEAM -
    # RECORD_SEAMS` is `{openclaw}` today, and `devin` is in neither — while the
    # `install` parser DOES accept it (`tortoise/__main__.py`: install's `choices`
    # list, ~60 lines above its `record` parser — not in this test module) — so
    # adding `devin` to
    # `record --harness` left all 40 tests green while `record on` then failed at
    # RUNTIME ("no capture seam for harness 'devin'"), i.e. exactly the defect this
    # test's docstring names. argparse renders its choice set in `--help`, so the
    # parser's REAL set is readable without reaching into its private structure,
    # and it is pinned EQUAL to the library's set — both directions at once.
    help_out = run("record", "--help")
    assert help_out.returncode == 0, help_out.stderr
    rendered = re.search(r"--harness \{([^}]+)\}", help_out.stdout)
    assert rendered, f"the help must render the accepted set: {help_out.stdout!r}"
    assert set(rendered.group(1).split(",")) == set(capture_install.RECORD_SEAMS), (
        "the parser's accepted set must BE the library's set; a name in neither "
        "table (e.g. `devin`) is the drift this pins")
    # ⛔ A REAL TOKEN, AND THE REASON PINNED (#14907 review round 4): a leading `--`
    # is parsed as an OPTION, so `--not-a-harness--` failed with "expected one
    # argument" — it stayed green even with `choices` widened to every string, a
    # barrier of exactly the class this test exists to remove.
    outside = run("record", "on", "--harness", "not-a-harness")
    assert outside.returncode != 0
    assert "invalid choice" in outside.stderr, outside.stderr
    # Every seam the library can act on is accepted by the parser, on BOTH
    # directions of the toggle (`--dry-run` keeps it from touching disk).
    for harness in sorted(capture_install.RECORD_SEAMS):
        on = run("record", "on", "--harness", harness, "--dry-run")
        assert on.returncode == 0, (harness, on.stderr)
        off = run("record", "off", "--harness", harness, "--dry-run")
        assert off.returncode == 0, (harness, off.stderr)
    assert set(capture_install.RECORD_SEAMS) == {
        # #15607: Antigravity's recorder is the hook pair we write into
        # ~/.gemini/config/, so `record on|off` owns it exactly as it owns
        # claude/codex/cursor's.
        "claude", "codex", "cursor", "pi", "hermes", "antigravity"}
    # And every recordable seam is a real capture seam.
    assert set(capture_install.RECORD_SEAMS) <= set(capture_install.CAPTURE_SEAM)
    # The consent-gated subset is exactly the seams whose shipped artifact gates
    # on TORTOISE_CAPTURE (claude's hooks read it in bash; codex/cursor shell out
    # to the gated CLI primitive). Pinned so a new seam must decide.
    # #15607: Antigravity joins them — its hooks shell out to
    # `tortoise sessions import`, whose consent gate refuses BEFORE anything is
    # written, so the per-machine opt-in really does gate filing.
    assert set(capture_install.CONSENT_GATED_SEAMS) == {
        "claude", "codex", "cursor", "antigravity"}


def test_cli_dir_acts_on_the_named_directory_not_on_the_cwd(cli, root, tmp_path):
    """`--dir` is advertised on the row's copied sentence, so it must be the
    directory acted on — not the caller's cwd.

    Mutation this catches: ignore `--dir` in `_cmd_record` (or drop
    `root=_P(getattr(args, "dir", "."))`). Measured before this test: `grep -n
    -- --dir tests/test_record_verb.py` → 0 matches, and the `cli` fixture always
    runs with `cwd == root`, so `.` and the real project directory COINCIDED and
    no assertion could tell them apart. With `--dir` ignored, an agent following
    the copied sentence installs into (or, worse, uninstalls from) its own cwd,
    silently, and every other test stays green.
    """
    _run_here, env = cli
    other = tmp_path / "other"
    other.mkdir()
    on = _run(("record", "on", "--harness", "claude", "--dir", str(other)), env, root)
    assert on.returncode == 0, on.stderr
    assert (other / ".claude" / "hooks" / "session-end.sh").is_file(), (
        "--dir must be the directory the recorder is installed into")
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists(), (
        "the caller's cwd must be untouched when --dir names another directory")
    # …and the destructive direction removes from `other`, not from the cwd.
    off = _run(("record", "off", "--harness", "claude", "--dir", str(other)), env, root)
    assert off.returncode == 0, off.stderr
    assert not (other / ".claude" / "hooks" / "session-end.sh").exists()
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists()


def test_cli_off_names_the_injection_half_only_where_the_seam_ships_one(cli):
    """The claude and cursor seams ship a session-start INJECTION hook in the
    SAME install contract (#2122 grades the pair as one generation), so removing
    the recorder removes it too. The verb must SAY that where it happens and must
    not say it where it does not — the first cut printed "still reaches Tortoise
    memory" over a run that had just deleted the injection (review P1)."""
    run, _env = cli
    # Hermes joins the group for a different reason than claude/cursor (#15545
    # review): its seam is ONE plugin module whose `register()` arms the recall
    # hook and the capture hooks together, so removing the recorder takes the
    # per-turn memory injection with it. The verb must say so there too.
    for harness in ("claude", "cursor", "hermes"):
        assert run("record", "on", "--harness", harness).returncode == 0
        off = run("record", "off", "--harness", harness)
        assert off.returncode == 0, off.stderr
        assert "session-start memory INJECTION went with the recorder" in off.stdout, (
            f"{harness}: the seam's injection half is part of what was removed")
        assert f"tortoise install {harness}` puts both back" in off.stdout
    # codex and pi have no injection half in the seam — never claim one.
    for harness in ("codex", "pi"):
        assert run("record", "on", "--harness", harness).returncode == 0
        off = run("record", "off", "--harness", harness)
        assert off.returncode == 0, off.stderr
        assert "INJECTION" not in off.stdout, f"{harness}: no injection half exists"
    # …and the clause belongs to a run that REMOVED something: a no-op or a
    # nothing-found run must not announce a loss that did not happen, nor offer
    # to restore an injection that was never installed (review round 3, P1).
    # ⛔ THE NO-OP ARM IS DRIVEN FOR EVERY RECORDABLE SEAM (#15545 review): it
    # resolves "the root that was read" through a harness-keyed dict, and a
    # harness missing from it — hermes was — raised an uncaught KeyError out of
    # the CLI on the SECOND `record off`, exactly where the contract promises
    # `changed=False` and no error. The loop was `("claude", "cursor")`, so the
    # defect was invisible in the suite that exists to grade this verb.
    for harness in sorted(capture_install.RECORD_SEAMS):
        second = run("record", "off", "--harness", harness)
        assert second.returncode == 0, (harness, second.stderr)
        assert "nothing to stop" in second.stdout, (harness, second.stdout)
        assert "Traceback" not in second.stderr, (harness, second.stderr)
        assert "INJECTION" not in second.stdout, (
            f"{harness}: a no-op run did not remove the injection")


def test_hermes_on_off_on_survives_a_pre_existing_install(cli):
    """`on` -> `off` -> `on` must work over an install from an OLDER version.

    That upgrade path is not hypothetical: this branch bumps `plugin.yaml`
    0.1.0 → 0.2.0, so EVERY existing install takes the backup branch on its next
    `record on`. The backup used to be written INSIDE the discovered plugin
    directory, and the ownership test is "the directory holds `__init__.py`" — so
    `record off`, which deletes only the two shipped names, left a directory
    holding just `__init__.py.bak` / `plugin.yaml.bak` that NO verb recognises:
    re-enabling was refused, `install hermes` refused to adopt it, and
    `--uninstall` refused to delete it (while still stripping the MCP entry).
    Recovery was a manual `rm -rf`.
    """
    run, env = cli

    # Seed the 0.1.0 copy: a differing `__init__.py` and manifest at our path.
    # (The fixture owns HOME, so resolve it from the CLI's env — not the test
    # process's, which would seed a directory the CLI never reads.)
    plugin_dir = capture_install.hermes_plugin_dir(Path(env["HOME"]))
    plugin_dir.mkdir(parents=True, exist_ok=True)
    # A real 0.1.0 module carries a Tortoise signature (the ownership guard
    # refuses an unsigned file rather than overwrite it); the inert import is
    # never executed here, and the differing BYTES are what triggers the backup.
    (plugin_dir / "__init__.py").write_text(
        "from tortoise import Tortoise  # 0.1.0\n")
    (plugin_dir / "plugin.yaml").write_text("name: tortoise-volunteer\n")
    entry = plugin_dir / "__init__.py"

    on = run("record", "on", "--harness", "hermes")
    assert on.returncode == 0, on.stderr
    assert "backed up" in on.stdout, on.stdout
    # The backup is OUTSIDE the discovered directory: nothing an install of ours
    # leaves inside it may be a file the ownership test cannot see through.
    inside = sorted(p.name for p in plugin_dir.iterdir())
    assert not [n for n in inside if ".bak" in n], (
        f"a backup inside the plugin directory strands it: {inside}")
    assert entry.exists(), "the entry module must still be installed"

    off = run("record", "off", "--harness", "hermes")
    assert off.returncode == 0, off.stderr
    assert not plugin_dir.exists(), (
        "the plugin directory must be gone, not left as un-adoptable residue")

    again = run("record", "on", "--harness", "hermes")
    assert again.returncode == 0, again.stderr

    # …and residue this installer's OWN artifacts produce is cleared too, not
    # described as "files this verb did not write":
    #  * a legacy in-directory `.bak` (an older head of this branch wrote them);
    #  * `__pycache__`, which HERMES writes by IMPORTING the plugin — the one
    #    residue that appears on a normal `on → (use) → off` cycle, and the exact
    #    dead end again when left (one import reproduces it).
    import shutil as _shutil

    run("record", "on", "--harness", "hermes")
    # A REAL legacy backup: the older installer's copy of the shipped manifest.
    # (The sweep proves provenance from BYTES, so a file that is not a copy of ours
    # is left alone — see the foreign-directory case below.)
    (plugin_dir / "plugin.yaml.bak").write_text(
        'name: tortoise-volunteer\nversion: "0.1.0"\n')
    cache = plugin_dir / "__pycache__"
    cache.mkdir()
    (cache / "__init__.cpython-312.pyc").write_bytes(b"\x00")
    dry = run("record", "off", "--harness", "hermes", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "would remove" in dry.stdout and "__pycache__" in dry.stdout, dry.stdout
    assert cache.is_dir(), "a dry run must not delete anything"
    final = run("record", "off", "--harness", "hermes")
    assert final.returncode == 0, final.stderr
    assert "backup residue" in final.stdout, final.stdout
    assert "previous import" in final.stdout, final.stdout
    assert not plugin_dir.exists(), (
        "a directory holding only OUR byte-code must not survive the removal")
    # The recovery the round-12 report had to do by hand is now the tool's job:
    # re-enabling works, and a directory that genuinely holds a foreign file is
    # still left alone and said so.
    assert run("record", "on", "--harness", "hermes").returncode == 0
    (plugin_dir / "their_module.py").write_text("# not ours\n")
    last = run("record", "off", "--harness", "hermes")
    assert last.returncode == 0, last.stderr
    assert plugin_dir.is_dir() and (plugin_dir / "their_module.py").exists(), (
        "a foreign file must keep the directory alive — and be named")
    assert "did not write" in last.stdout, last.stdout
    _shutil.rmtree(plugin_dir)

    # ⛔ A LOCALLY EDITED ARTIFACT MUST SURVIVE THE RUN THAT BACKS IT UP. The
    # removal backs a differing entry module up before deleting it — and its own
    # `.bak` residue sweep then deleted that brand-new backup, printing "backed
    # up …" and "removed … (backup residue)" in the same run. Measured: the
    # user's edit existed nowhere afterwards.
    marker = "# USER_LOCAL_EDIT_MARKER_15581\n"
    assert run("record", "on", "--harness", "hermes").returncode == 0
    entry = plugin_dir / "__init__.py"
    entry.write_text(entry.read_text() + marker)
    off = run("record", "off", "--harness", "hermes")
    assert off.returncode == 0, off.stderr
    assert "backed up" in off.stdout, off.stdout
    survivors = [p for p in plugin_dir.parent.rglob("*") if p.is_file()
                 and marker in p.read_text(errors="ignore")]
    assert survivors, (
        "the backup the run just announced was swept in the same run:\n"
        + off.stdout)
    assert not plugin_dir.exists(), (
        "the removal must finish: no directory left once its files are gone")

    # ⛔ A DIFFERING MANIFEST MUST NOT STRAND EITHER. `_looks_like_our_script` reads
    # CODE signatures, which a YAML manifest cannot carry — so a stale
    # `plugin.yaml` from an older release (exactly what the 0.1.0 -> 0.2.0 bump
    # leaves on every pre-bump install) was "left in place", and the directory then
    # refused `record on`, `install hermes` AND `--uninstall`. The directory's entry
    # module is the ownership proof, and it carries to the manifest.
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "__init__.py").write_text("from tortoise import Tortoise  # 0.1.0\n")
    (plugin_dir / "plugin.yaml").write_text('name: tortoise-volunteer\nversion: "0.1.0"\n')
    old_off = run("record", "off", "--harness", "hermes")
    assert old_off.returncode == 0, old_off.stderr
    assert "does not look like a Tortoise artifact" not in old_off.stdout, (
        old_off.stdout)
    assert not plugin_dir.exists(), (
        "a stale manifest from an older release stranded the directory:\n"
        + old_off.stdout)
    assert run("record", "on", "--harness", "hermes").returncode == 0

    # A genuinely FOREIGN directory must be left COMPLETELY alone — including a
    # user's own `<name>.bak` next to it. ⛔ The residue sweep used to run
    # unconditionally over a directory the same run had just refused as foreign, so
    # it unlinked the user's backup with no copy kept while printing a provenance
    # claim the run had just denied — and the deletion bought nothing, because the
    # artifacts were left and the `rmdir` could not succeed.
    assert run("record", "off", "--harness", "hermes").returncode == 0
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "__init__.py").write_text("# not tortoise at all\n")
    (plugin_dir / "plugin.yaml").write_text("name: theirs\n")
    (plugin_dir / "__init__.py.bak").write_text("USER_BACKUP_15581\n")
    # ⛔ A REAL MEDIA `__pycache__`: importing a foreign `__init__.py` at OUR path
    # produces exactly `__init__.<tags>.pyc`, and the byte-code embeds its source
    # PATH — so it contains "tortoise-volunteer" whatever it imports. A filename
    # alone is not provenance (that was the last hole: it deleted a foreign
    # plugin irrecoverably when byte-code was all that was left).
    import py_compile

    foreign_cache = plugin_dir / "__pycache__"
    foreign_cache.mkdir()
    py_compile.compile(
        str(plugin_dir / "__init__.py"),
        cfile=str(foreign_cache / "__init__.cpython-312.pyc"))
    foreign = run("record", "off", "--harness", "hermes")
    assert foreign.returncode == 0, foreign.stderr
    assert (plugin_dir / "plugin.yaml").exists(), (
        "a foreign directory's manifest must never be deleted")
    assert (plugin_dir / "__init__.py.bak").read_text() == "USER_BACKUP_15581\n", (
        "a user's own backup inside a foreign directory must never be deleted")
    assert (plugin_dir / "__pycache__" / "__init__.cpython-312.pyc").exists(), (
        "a foreign __pycache__ must never be recursed into, whatever its pyc is "
        "named — `<entry>.<tags>.pyc` is what ANY plugin here compiles to")
    assert "not provably a copy of ours" in foreign.stdout, foreign.stdout

    # …and OUR bytes as a `.bak` beside a LIVE foreign entry module are still not
    # proof about the cache: a user who forked the plugin keeps our bytes as the
    # backup, and the run refused the live module two lines earlier.
    (plugin_dir / "__init__.py.bak").write_text(
        (_REPO_ROOT / "tortoise" / "hermes-plugin" / "__init__.py").read_text())
    foreign2 = run("record", "off", "--harness", "hermes")
    assert foreign2.returncode == 0, foreign2.stderr
    assert (plugin_dir / "__pycache__" / "__init__.cpython-312.pyc").exists(), (
        "a `.bak` of ours must not license deleting a cache produced by the "
        "FOREIGN live module the same run just refused:\n" + foreign2.stdout)
    _shutil.rmtree(plugin_dir)

    # …while OUR residue in a directory whose entry module is gone is still
    # cleared (that is the stranded state the cleanup exists for).
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.yaml.bak").write_text(
        'name: tortoise-volunteer\nversion: "0.1.0"\n')
    # Both halves, as the older installer left them — the `.bak` of the ENTRY
    # module is the second ownership proof the cache needs (the entry itself is
    # gone, so nothing proves the `__pycache__` by its name alone).
    (plugin_dir / "__init__.py.bak").write_text(
        (_REPO_ROOT / "tortoise" / "hermes-plugin" / "__init__.py").read_text())
    (plugin_dir / "__pycache__").mkdir()
    (plugin_dir / "__pycache__").joinpath("__init__.cpython-312.pyc").write_bytes(b"x")
    rescued = run("record", "off", "--harness", "hermes")
    assert rescued.returncode == 0, rescued.stderr
    assert not plugin_dir.exists(), (
        "our own residue must still be cleared so the directory can come down:\n"
        + rescued.stdout)
    assert run("record", "on", "--harness", "hermes").returncode == 0
    assert run("record", "off", "--harness", "hermes").returncode == 0

    # And a SYMLINKED `__pycache__` is unlinked (never followed) so the directory
    # can still come down — leaving it was an honest sentence over a dead end.
    assert run("record", "on", "--harness", "hermes").returncode == 0
    outside = plugin_dir.parent / "external-cache"
    outside.mkdir()
    (outside / "keep.pyc").write_bytes(b"PRECIOUS")
    (plugin_dir / "__pycache__").symlink_to(outside, target_is_directory=True)
    link_dry = run("record", "off", "--harness", "hermes", "--dry-run")
    assert "would unlink" in link_dry.stdout and "never followed" not in link_dry.stdout, (
        link_dry.stdout)
    link_off = run("record", "off", "--harness", "hermes")
    assert link_off.returncode == 0, link_off.stderr
    assert not plugin_dir.exists(), link_off.stdout
    assert (outside / "keep.pyc").read_bytes() == b"PRECIOUS", (
        "the symlink's target must be untouched")
    _shutil.rmtree(outside)


def test_hermes_off_names_the_root_and_the_copy_it_cannot_see(cli):
    """`record` acts on the HOME root; `install hermes --dir` writes a SECOND, and
    the verb must not answer for the machine over it.

    Hermes' read seam is HOME-scoped (`$HERMES_HOME/plugins/tortoise-volunteer`),
    but the installer also writes a project-local copy the harness loads too, so
    "on this machine" was a claim about a machine that may still be armed — the
    absence-from-one-root error the Claude arm already answers, in the other
    direction. The sentence must name the root it handled and the verb that
    removes every copy.
    """
    run, _env = cli
    assert run("record", "on", "--harness", "hermes").returncode == 0
    off = run("record", "off", "--harness", "hermes")
    assert off.returncode == 0, off.stderr
    assert "no longer records Tortoise sessions in " in off.stdout, off.stdout
    assert os.path.join(".hermes", "plugins", "tortoise-volunteer") in off.stdout
    assert "no longer records Tortoise sessions on this machine" not in off.stdout, (
        "the HOME root is not the whole machine: `install hermes --dir` writes "
        "a second copy this verb does not touch")
    # ⛔ The remedy must be a command that WORKS: `--dir` is ignored by this
    # HOME-scoped seam, so "re-run this with the same --dir" removed nothing
    # (measured). The verb that owns every copy is `install hermes`.
    assert "install hermes --dir <project> --uninstall" in off.stdout
    # The same scope on the positive claim, for the same reason.
    on = run("record", "on", "--harness", "hermes")
    assert on.returncode == 0, on.stderr
    assert "now records Tortoise sessions in " in on.stdout, on.stdout
    assert "now records Tortoise sessions on this machine" not in on.stdout


def test_pi_off_does_not_claim_a_stop_while_a_producer_still_loads(cli, home):
    """Mutation: print "no longer records" from `changed` alone, discarding the
    ⚠️ note `_remove_pi` raised — measured: one run said both. A dot-prefixed
    legacy directory IS loaded by Pi (only its entry point being renamed retires
    it), so a box whose install failed at that step can still capture."""
    from tortoise import capture_install

    run, _env = cli
    assert run("record", "on", "--harness", "pi").returncode == 0
    ext = home / ".pi" / "agent" / "extensions"
    # A legacy producer that Pi still loads: the dot-prefixed directory keeps its
    # loadable entry point.
    legacy = ext / capture_install.PI_DISABLED_DIRNAME
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "index.ts").write_text("// legacy capture producer\n")
    assert capture_install._pi_entry_is_loadable(legacy) is True

    off = run("record", "off", "--harness", "pi")
    assert off.returncode == 0, off.stderr
    assert "still loads and may capture" in off.stdout
    assert "no longer records" not in off.stdout, (
        "the recorder is gone but the machine may still record — the clean "
        "sentence would be false")
    assert "may STILL record" in off.stdout


def test_a_removal_failure_is_not_reported_as_a_failed_install(home, monkeypatch):
    """Mutation: reuse `_install_failed` for the removal path — the user is told a
    seam is "NOT fully installed" by a run whose direction is the opposite."""
    from tortoise import capture_install

    assert install_capture("pi", home=home).ok

    def _boom(self):
        raise OSError(13, "permission denied", str(self))

    monkeypatch.setattr(Path, "unlink", _boom)
    res = remove_capture("pi", home=home)
    monkeypatch.undo()
    assert not res.ok
    assert "stop failed" in res.error
    assert "NOT fully removed" in res.error
    assert "install failed" not in res.error
    assert "NOT fully installed" not in res.error
    assert capture_install.PI_EXTENSION_NAME in res.error


def test_a_half_removal_keeps_the_receipt_of_what_it_already_deleted(root, monkeypatch):
    """Mutation: let an artifact failure escape `_remove_layout_seam` — the
    collected `actions` are LOCAL, so they are dropped and the failure line points
    at a list that is always empty, on exactly the path where the user needs it
    (registrations already gone, scripts partly deleted)."""
    assert install_capture("claude", root=root).ok
    hooks = root / ".claude" / "hooks"
    real_unlink = Path.unlink
    calls = {"n": 0}

    def _fail_on_second(self):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(13, "permission denied", str(self))
        return real_unlink(self)

    monkeypatch.setattr(Path, "unlink", _fail_on_second)
    res = remove_capture("claude", root=root)
    monkeypatch.undo()
    assert not res.ok
    assert "NOT fully removed" in res.error
    # the receipt survives: the registration removal is named, and so is the
    # single script this run already deleted.
    assert any("registrations from" in a for a in res.actions), res.actions
    deleted = [a for a in res.actions if a.startswith("deleted ")]
    assert len(deleted) == 1, res.actions
    # and the run stopped where it failed: the other two scripts survive
    assert len(list(hooks.glob("*.sh"))) == 2


def test_cli_no_op_names_the_resolved_root_for_every_home_scoped_seam(cli, home):
    """Every HOME-scoped no-op sentence must name a RESOLVED path, read from the
    seam's own resolver — never a shell expression (final review, P2)."""
    run, _env = cli
    expected = {
        "codex": home / ".codex" / "hooks.json",
        "cursor": home / ".cursor" / "hooks.json",
        "pi": home / ".pi" / "agent" / "extensions",
    }
    for harness, path in expected.items():
        res = run("record", "off", "--harness", harness)
        assert res.returncode == 0, res.stderr
        assert str(path) in res.stdout, (harness, res.stdout)
        # The SCOPE SENTENCE must carry no shell expression — the HINT may name
        # the variable, because that is the lever the user needs.
        scope_line = next(line for line in res.stdout.splitlines()
                          if "recorder found in" in line)
        scope_only = scope_line.split(" — nothing to stop")[0]
        assert "$" not in scope_only, (harness, scope_only)
        assert "~" not in scope_only, (harness, scope_only)


def test_mcp_config_is_never_touched(cli, root):
    """The copied sentence promises 'Leave the MCP connection in place'."""
    mcp = root / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": "python3", "args": ["-m", "tortoise.mcp_bridge"]}}}))
    before = mcp.read_bytes()
    run, _env = cli
    assert run("record", "on", "--harness", "claude").returncode == 0
    assert run("record", "off", "--harness", "claude").returncode == 0
    assert mcp.read_bytes() == before


def test_record_verb_syncs_install_probe_active_flag(monkeypatch, tmp_path):
    """#14958 / #15764: `record on` posts active=True and `record off` posts
    active=False to /v1/sessions/install-probe; dry runs post nothing."""
    from types import SimpleNamespace

    import tortoise.__main__ as m

    calls = []
    monkeypatch.setattr(m, "_post_install_probe",
                        lambda harness, *, active: calls.append((harness, active)) or True)
    # dry-run posts nothing
    rc = m._cmd_record(SimpleNamespace(state="on", harness="claude", dir=str(tmp_path), dry_run=True))
    assert rc == 0
    assert calls == []
    # record on posts active=True
    rc = m._cmd_record(SimpleNamespace(state="on", harness="claude", dir=str(tmp_path), dry_run=False))
    assert rc == 0
    assert calls == [("claude", True)]
    # record off removes what was installed and posts active=False
    rc = m._cmd_record(SimpleNamespace(state="off", harness="claude", dir=str(tmp_path), dry_run=False))
    assert rc == 0
    assert calls == [("claude", True), ("claude", False)]
