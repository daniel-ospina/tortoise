"""#14907 — `tortoise record on|off --harness <h>`: stopping recording is a verb.

WHAT THIS FILE PINS, and why each assertion exists.

The owner's spec (#14907) asks for a command that names the FUNCTION ("record"),
not the mechanism, because the dashboard hands the user a sentence to give their
agent and the agent has to be able to act on it. Before this, the only thing in
the product that could uninstall a recorder printed manual delete instructions —
there was no removal primitive in ``capture_install`` at all.

⛔ THE DANGEROUS HALF IS THE REMOVAL. ``install_capture`` merges into documents
the user also owns; a removal that mis-classifies ownership deletes a hook the
user wrote, and unlike an over-eager install (which backs a differing file up)
a delete of the wrong file is unrecoverable. So every test here is about the
BOUNDARY: what is removed (only artifacts this installer wrote), what survives
(every other hook, event, key and file), and what happens when the answer is
not knowable (refuse, remove nothing, exit non-zero).

Every test drives the REAL seam — ``tortoise.capture_install.remove_capture`` or
the REAL CLI — and asserts the RESOLVED OUTCOME ON DISK (bytes, the merged
document, exit code, which files exist), never source text. Each docstring names
the mutation that turns it RED.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tortoise import capture_install, hook_install
from tortoise.capture_install import install_capture, remove_capture

_PY = sys.executable
_REPO_ROOT = Path(__file__).resolve().parent.parent
_CLAUDE_HOOKS = _REPO_ROOT / "tortoise" / "claude-hooks"


def _run(argv, env, cwd, timeout=180):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        env=env, cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
    )


@pytest.fixture
def home(tmp_path) -> Path:
    """An isolated HOME — the HOME-scoped seams must not touch the real one."""
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def root(tmp_path) -> Path:
    """The project directory a Claude Code install writes into."""
    r = tmp_path / "proj"
    r.mkdir()
    return r


@pytest.fixture
def cli(root, home):
    """A CLI runner whose HOME and project root are both temp dirs."""
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        # Hermetic: an ambient CODEX_HOME would send a codex run into the REAL
        # ~/.codex (tests/conftest.py scrubs it too; this is belt-and-braces).
        "CODEX_HOME": "",
    }

    def run(*argv):
        return _run(argv, env, root)

    return run


def _settings(root: Path) -> dict:
    return json.loads((root / ".claude" / "settings.json").read_text())


def _write_settings(root: Path, document: dict) -> None:
    path = root / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


#: A user's OWN hook, in the one event our install also registers. It shares the
#: document with ours, which is the ordinary case the merge was built for and
#: therefore the ordinary case the removal must survive.
_USER_HOOK = {
    "matcher": "",
    "hooks": [{"type": "command", "command": "echo the-user-own-hook", "timeout": 5}],
}


# ── Claude Code: the removal, and what it must not take ──────────────────


def test_claude_off_removes_only_our_hooks_and_keeps_the_users_own(root):
    """The core contract, both directions: our three scripts and their three
    registrations go; the user's own SessionEnd hook, the unrelated top-level
    key, and the file's other events stay byte-identical.

    Mutation: remove the whole event list instead of subtracting our handlers
    (the user's hook disappears) — or only remove registrations and skip the
    files (the scripts survive)."""
    _write_settings(root, {"model": "opus", "hooks": {"SessionEnd": [_USER_HOOK]}})
    assert install_capture("claude", root=root).ok

    installed = _settings(root)
    assert "SessionStart" in installed["hooks"]  # precondition: we did install
    for name in capture_install.CLAUDE_SCRIPTS:
        assert (root / ".claude" / "hooks" / name).is_file()

    result = remove_capture("claude", root=root)
    assert result.ok, result.error
    assert result.changed is True

    after = _settings(root)
    assert after["hooks"]["SessionEnd"] == [_USER_HOOK], (
        "the user's own SessionEnd hook must survive the removal byte-for-byte")
    assert after.get("hooks") == {"SessionEnd": [_USER_HOOK]}, (
        "every event this installer added must be gone — an empty list or a "
        f"leftover `hooks` key means the subtraction did not clean up: {after}")
    assert after["model"] == "opus", "unrelated top-level keys are never touched"
    hooks_dir = root / ".claude" / "hooks"
    assert not any((hooks_dir / n).exists()
                   for n in capture_install.CLAUDE_SCRIPTS)


def test_claude_off_leaves_a_foreign_handler_that_shares_our_entry_array(root):
    """Ownership is per HANDLER, not per entry: a wrapper entry the user added
    around our command — two handlers in ONE `hooks` array — must keep the
    foreign one and keep the entry itself.

    Mutation: drop the whole entry whenever any handler in it is ours."""
    _write_settings(root, {"hooks": {}})
    assert install_capture("claude", root=root).ok
    document = _settings(root)
    entry = document["hooks"]["SessionEnd"][0]
    assert len(entry["hooks"]) == 1 and "session-end.sh" in entry["hooks"][0]["command"]
    entry["hooks"].append(
        {"type": "command", "command": "/usr/local/bin/my-wrapper.sh", "timeout": 9})
    _write_settings(root, document)

    assert remove_capture("claude", root=root).ok
    after = _settings(root)
    assert after["hooks"]["SessionEnd"] == [{
        "matcher": "",
        "hooks": [{"type": "command",
                   "command": "/usr/local/bin/my-wrapper.sh", "timeout": 9}],
    }], f"the user's handler and its entry must survive: {after}"


def test_claude_off_is_idempotent_and_says_nothing_was_removed(cli, root):
    """A verb named for the FUNCTION is declarative: `off` twice lands the same
    state, exits 0, and NEVER prints a success sentence over the no-op.

    Mutation: treat the absent state as an error (exit != 0) — or print the
    "recording is off — the recorder was removed" line on the second run."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    first = cli("record", "off", "--harness", "claude")
    assert first.returncode == 0, first.stderr
    assert "recording is off" in first.stdout
    settings_after_first = (root / ".claude" / "settings.json").read_bytes()
    mtimes = {p.name: p.stat().st_mtime_ns
              for p in (root / ".claude" / "hooks").iterdir()}

    second = cli("record", "off", "--harness", "claude")
    assert second.returncode == 0, (
        f"a declarative no-op must not fail: {second.stderr}")
    assert "nothing was removed" in second.stdout
    assert "the recorder was removed" not in second.stdout, (
        "the no-op must not print the success sentence")
    assert (root / ".claude" / "settings.json").read_bytes() == settings_after_first
    assert {p.name: p.stat().st_mtime_ns
            for p in (root / ".claude" / "hooks").iterdir()} == mtimes


def test_claude_off_no_op_names_the_paths_it_checked(cli, root):
    """A no-op that names no path is indistinguishable from one that looked in
    the wrong place — the answer has to be inspectable.

    Mutation: drop `InstallResult.checked` (or stop printing it)."""
    result = cli("record", "off", "--harness", "claude")
    assert result.returncode == 0
    for name in capture_install.CLAUDE_SCRIPTS:
        assert str(root / ".claude" / "hooks" / name) in result.stdout
    assert str(root / ".claude" / "settings.json") in result.stdout


def test_off_then_on_restores_a_recorder_the_drift_check_reads_as_current(cli, root):
    """`on` after `off` is a real install, not a second code path: the existing
    drift detector (`tortoise hooks status`) must read the result as current.

    Mutation: make `on` a no-op when the state "looks" installed — or remove
    a registration `on` does not re-add."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    assert cli("record", "off", "--harness", "claude").returncode == 0
    off_status = cli("hooks", "status", "--harness", "claude")
    assert off_status.returncode != 0, (
        "precondition: with no recorder installed, the drift check is not "
        f"green: {off_status.stdout}")

    back_on = cli("record", "on", "--harness", "claude")
    assert back_on.returncode == 0, back_on.stderr
    status = cli("hooks", "status", "--harness", "claude")
    assert status.returncode == 0, (
        f"`record on` must land an artifact `hooks status` calls current: "
        f"{status.stdout}{status.stderr}")
    assert "are current" in status.stdout
    for name in capture_install.CLAUDE_SCRIPTS:
        path = root / ".claude" / "hooks" / name
        assert path.is_file()
        assert path.stat().st_mode & stat.S_IXUSR


def test_claude_off_refuses_a_foreign_file_at_our_path_and_removes_nothing(
        cli, root, home):
    """⛔ THE P0: a file at OUR path that is not ours. `off` must delete nothing
    at all — not the foreign file, and not the two genuine scripts beside it,
    which is why the verification pass runs BEFORE any deletion.

    Mutation: delete scripts as you verify them (script 1 and 2 are gone, the
    run then refuses on script 3) — the classic half-removal."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    foreign = root / ".claude" / "hooks" / "session-end.sh"
    foreign.write_text("#!/bin/sh\necho somebody elses hook\n", encoding="utf-8")
    before = _settings(root)

    result = cli("record", "off", "--harness", "claude")
    assert result.returncode != 0, "a foreign artifact must be a refusal"
    assert "Refusing" in result.stderr
    assert str(foreign) in result.stderr, "the refusal names what it found"
    assert foreign.read_text(encoding="utf-8").endswith("somebody elses hook\n")
    assert _settings(root) == before, "no registration was touched"
    for name in ("session-start.sh", "session-turn.sh"):
        assert (root / ".claude" / "hooks" / name).is_file(), (
            "a refusal must not have removed anything — a half-removal is "
            "worse than no removal")


def test_claude_off_refuses_a_signature_matching_foreign_hook(cli, root, home):
    """⛔ THE OTHER P0 SHAPE, and the one the sibling above could not see: a
    user's OWN hook that merely MENTIONS a Tortoise identifier.

    `hook_install._looks_like_our_script` is documented as FAIL-OPEN toward
    "ours" — its own contract says the installer that uses it never DELETES,
    and "do not read the tuple as a security boundary". A delete therefore
    cannot stand on that sniff: a hand-written hook that exports
    `TORTOISE_API_KEY` (an ordinary thing for a user to write) is classified
    ours, deregistered, and unlinked with no way back.

    Mutation: license the delete on `_looks_like_our_script` instead of on
    positive proof (shipped bytes or our `tortoise-hook-version` marker) — the
    user's hook is removed and its registration dropped."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    foreign = root / ".claude" / "hooks" / "session-end.sh"
    foreign.write_text(
        "#!/bin/sh\n"
        "# my own hook, nothing to do with the product's installer\n"
        'export TORTOISE_API_KEY="$MY_OWN_KEY"\n'
        "echo my own teardown\n",
        encoding="utf-8",
    )
    before = _settings(root)

    result = cli("record", "off", "--harness", "claude")
    assert result.returncode != 0, (
        "a file that is not provably ours must be a refusal — a substring "
        "sniff is not evidence a DELETE may stand on")
    assert "Refusing" in result.stderr
    assert str(foreign) in result.stderr, "the refusal names what it found"
    assert "my own teardown" in foreign.read_text(encoding="utf-8"), (
        "the user's hook was deleted on the strength of a substring")
    assert _settings(root) == before, (
        "the registration was dropped for a hook that was never ours")
    for name in ("session-start.sh", "session-turn.sh"):
        assert (root / ".claude" / "hooks" / name).is_file(), (
            "the refusal must come from pass 1 — nothing removed")


def test_claude_off_refuses_a_settings_shape_it_cannot_subtract_from(
        cli, root, home):
    """⛔ A HALF-REMOVAL REPORTED AS CLEAN (#14935 review, P1).

    `remove_capture_hooks` cannot subtract from a shape it does not understand,
    so it returns 0 — historically indistinguishable from "nothing of ours is
    present", after which pass 2 deleted every script anyway. The registrations
    then invoked files that no longer exist, and the verb printed success. The
    install side already refuses this shape (`_merge_capture_hooks` raises
    `'"<event>" entries are not a list'`), so the removal must refuse too — in
    pass 1, before any write.

    Mutation: drop `_capture_hook_shape_refusal` from pass 1 — the scripts are
    deleted and the command exits 0."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    settings = root / ".claude" / "settings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    # An object where the merge writes a LIST: a shape this installer never
    # writes, and never overwrites.
    data["hooks"]["SessionStart"] = {"matcher": "", "hooks": []}
    settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    before = settings.read_text(encoding="utf-8")

    result = cli("record", "off", "--harness", "claude")
    assert result.returncode != 0, (
        "an unreadable registration shape must refuse; a zero from "
        "`remove_capture_hooks` is not evidence that nothing of ours is here")
    assert "Refusing" in result.stderr
    assert "not a list" in result.stderr, (
        f"the refusal names the shape; got: {result.stderr}")
    assert settings.read_text(encoding="utf-8") == before, (
        "nothing may be written when the document is refused")
    for name in capture_install.CLAUDE_SCRIPTS:
        assert (root / ".claude" / "hooks" / name).is_file(), (
            "this is the half-removal: the scripts were deleted over a "
            "registration document that still invokes them")


def test_claude_off_refuses_a_symlink_at_our_path_and_removes_nothing(root, tmp_path):
    """A symlink at our path is not evidence that the LINK is ours; unlinking it
    would destroy a user's link. Refuse, remove nothing.

    Mutation: `unlink()` unconditionally instead of refusing a symlink."""
    assert install_capture("claude", root=root).ok
    target = tmp_path / "users-own-script.sh"
    target.write_text("#!/bin/sh\necho kept\n", encoding="utf-8")
    link = root / ".claude" / "hooks" / "session-end.sh"
    link.unlink()
    link.symlink_to(target)

    result = remove_capture("claude", root=root)
    assert not result.ok
    assert "symlink" in result.error
    assert link.is_symlink() and target.exists()
    for name in ("session-start.sh", "session-turn.sh"):
        assert (root / ".claude" / "hooks" / name).is_file()


def test_claude_off_refuses_unparsable_settings_without_touching_the_scripts(root):
    """The registration document is half the seam. If it cannot be read, the
    removal cannot be completed — and completing only the file half would leave
    a live registration pointing at a missing script.

    Mutation: delete the scripts first and parse the document afterwards."""
    assert install_capture("claude", root=root).ok
    settings = root / ".claude" / "settings.json"
    settings.write_text("{not json", encoding="utf-8")

    result = remove_capture("claude", root=root)
    assert not result.ok
    assert "not valid JSON" in result.error
    for name in capture_install.CLAUDE_SCRIPTS:
        assert (root / ".claude" / "hooks" / name).is_file()
    assert settings.read_text(encoding="utf-8") == "{not json"


def test_off_backs_up_a_locally_edited_artifact_before_deleting_it(root):
    """Authorship is not equality: a user's edit to OUR hook keeps the marker,
    so it is provably ours and provably not what we shipped. Deleting it with
    no copy is unrecoverable (`install pi --uninstall` documents the same
    hazard).

    Mutation: delete without the `.bak` — the edit is gone forever."""
    assert install_capture("claude", root=root).ok
    edited = root / ".claude" / "hooks" / "session-end.sh"
    original = edited.read_text(encoding="utf-8")
    edited.write_text(original + "\n# my local tweak\n", encoding="utf-8")

    result = remove_capture("claude", root=root)
    assert result.ok, result.error
    assert not edited.exists()
    backups = list((root / ".claude" / "hooks").glob("session-end.sh.bak*"))
    assert len(backups) == 1
    assert "my local tweak" in backups[0].read_text(encoding="utf-8"), (
        "the `.bak` must hold the user's bytes, not the shipped ones")


def test_off_dry_run_classifies_everything_and_writes_nothing(root):
    """`--dry-run` runs the same verification pass and reports it; the files,
    the document and their mtimes are untouched.

    Mutation: let the dry run fall through to the deletions."""
    _write_settings(root, {"hooks": {"SessionEnd": [_USER_HOOK]}})
    assert install_capture("claude", root=root).ok
    before = _settings(root)
    hooks_dir = root / ".claude" / "hooks"
    mtimes = {p.name: p.stat().st_mtime_ns for p in hooks_dir.iterdir()}

    result = remove_capture("claude", root=root, dry_run=True)
    assert result.ok, result.error
    assert all(a.startswith("[dry-run]") for a in result.actions), result.actions
    assert _settings(root) == before
    assert {p.name: p.stat().st_mtime_ns for p in hooks_dir.iterdir()} == mtimes


# ── Codex and Cursor: the same engine, driven by their layouts ───────────


def test_codex_off_removes_the_script_and_its_registration_only(home):
    """Codex is HOME-scoped and registers an ABSOLUTE path. The removal is the
    same layout-driven engine, so it must classify that absolute path as ours
    while leaving a foreign SessionEnd entry alone.

    Mutation: match registrations by text/prefix instead of the shared
    `_invokes_script` classifier (a foreign absolute path is then removed too,
    or ours is missed)."""
    assert install_capture("codex", home=home).ok
    hooks_json = home / ".codex" / "hooks.json"
    script = home / ".codex" / "hooks" / capture_install.CODEX_SCRIPT_NAME
    assert script.is_file()
    document = json.loads(hooks_json.read_text())
    document["hooks"][capture_install.CODEX_EVENT].append(
        {"hooks": [{"type": "command", "command": "/opt/other/hook.sh"}]})
    document["other"] = {"keep": True}
    hooks_json.write_text(json.dumps(document, indent=2) + "\n")

    result = remove_capture("codex", home=home)
    assert result.ok, result.error
    after = json.loads(hooks_json.read_text())
    assert after["hooks"][capture_install.CODEX_EVENT] == [
        {"hooks": [{"type": "command", "command": "/opt/other/hook.sh"}]}]
    assert after["other"] == {"keep": True}
    assert not script.exists()


def test_cursor_off_removes_both_halves_and_only_their_events(home):
    """Cursor's seam is TWO scripts and TWO events (`sessionEnd` capture +
    `sessionStart` injection, #2122) in a FLAT entry shape. Both must go, a
    user's own `sessionEnd` entry must stay, and the document's `version` key
    must stay with it (we cannot prove we added that).

    Mutation: remove only `layout.scripts[0]`'s event — the injection half
    stays live and the harness keeps calling a script that is gone."""
    assert install_capture("cursor", home=home).ok
    hooks_json = home / ".cursor" / "hooks.json"
    document = json.loads(hooks_json.read_text())
    assert len(document["hooks"]["sessionEnd"]) == 1
    document["hooks"]["sessionEnd"].append({"command": "/opt/other/cursor.sh"})
    hooks_json.write_text(json.dumps(document, indent=2) + "\n")

    result = remove_capture("cursor", home=home)
    assert result.ok, result.error
    after = json.loads(hooks_json.read_text())
    assert after["hooks"]["sessionEnd"] == [{"command": "/opt/other/cursor.sh"}]
    assert "sessionStart" not in after["hooks"], (
        "the injection half's event must be cleaned up too")
    assert after["version"] == 1, "an unprovable key is never removed"
    hooks_dir = home / ".cursor" / "hooks"
    assert sorted(p.name for p in hooks_dir.iterdir()) == []


# ── Pi and OpenClaw: the non-shell seams ────────────────────────────────


def test_pi_off_removes_both_extensions_and_leaves_a_foreign_one(home):
    """Pi's install writes TWO artifacts (capture + the per-turn read seam,
    #2119) into a directory shared with every other extension the user has.
    Both go; the user's own extension survives.

    Mutation: delete the whole `extensions/` directory, or skip the volunteer
    half (the read seam keeps loading after recording was switched off)."""
    extensions = home / ".pi" / "agent" / "extensions"
    extensions.mkdir(parents=True)
    (extensions / "someone-elses.ts").write_text("// theirs\n", encoding="utf-8")
    assert install_capture("pi", home=home).ok
    capture_ext = extensions / capture_install.PI_EXTENSION_NAME
    read_ext = extensions / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert capture_ext.is_file() and read_ext.is_file()

    result = remove_capture("pi", home=home)
    assert result.ok, result.error
    assert not capture_ext.exists()
    assert not read_ext.exists(), "the read half is part of the same seam"
    assert (extensions / "someone-elses.ts").read_text(encoding="utf-8") == "// theirs\n"


def test_pi_off_refuses_a_foreign_file_at_the_capture_path(home):
    """⛔ The extensions directory is shared; a foreign file at our artifact's
    path is not ours to delete. Refuse, remove nothing (including our own
    volunteer artifact beside it).

    Mutation: `unlink()` the path whenever it exists."""
    extensions = home / ".pi" / "agent" / "extensions"
    extensions.mkdir(parents=True)
    foreign = extensions / capture_install.PI_EXTENSION_NAME
    foreign.write_text("// not ours at all\n", encoding="utf-8")
    volunteer = extensions / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    volunteer.write_text("// shipped volunteer, provably ours\n", encoding="utf-8")

    result = remove_capture("pi", home=home)
    assert not result.ok
    assert "Refusing" in result.error
    assert foreign.read_text(encoding="utf-8") == "// not ours at all\n"
    assert volunteer.exists(), "a refusal removes nothing at all"


def test_openclaw_off_removes_the_plugin_dir_and_its_enablement(home):
    """OpenClaw's seam is a plugin DIRECTORY plus `plugins.entries.tortoise`.
    Both go; another plugin's entry and the user's own `plugins.allow` entry
    stay (we cannot prove we added the allow entry, and an inert one is
    reported instead of guessed at)."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(json.dumps({
        "plugins": {"entries": {"other": {"enabled": True}}, "allow": ["other", "tortoise"]},
        "unrelated": 1,
    }, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    assert plugin_dir.is_dir()

    result = remove_capture("openclaw", home=home)
    assert result.ok, result.error
    assert not plugin_dir.exists()
    after = json.loads((state / "openclaw.json").read_text())
    assert after["plugins"]["entries"] == {"other": {"enabled": True}}
    assert after["plugins"]["allow"] == ["other", "tortoise"], (
        "the allow entry is unprovable, so it stays — and the run says so")
    assert any("allow" in a for a in result.actions), (
        "the report must name the allow entry it left behind")
    assert after["unrelated"] == 1


def test_openclaw_off_refuses_a_foreign_file_inside_the_plugin_dir(home):
    """A user's file dropped into our plugin directory makes the directory not
    ours: an `rm -rf` would take it. Refuse, delete nothing.

    Mutation: `shutil.rmtree(plugin_dir)` without inspecting the contents."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(json.dumps(
        {"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    (plugin_dir / "user-notes.md").write_text("mine\n", encoding="utf-8")

    result = remove_capture("openclaw", home=home)
    assert not result.ok
    assert "user-notes.md" in result.error
    assert (plugin_dir / capture_install.OPENCLAW_ENTRY_NAME).is_file()
    assert (plugin_dir / "user-notes.md").read_text(encoding="utf-8") == "mine\n"


# ── the verb's own surface ──────────────────────────────────────────────


def test_unknown_harness_is_refused(tmp_path):
    """`remove_capture` (like `install_capture`) refuses a harness it has no
    seam for rather than doing nothing successfully.

    Mutation: fall through to a default branch."""
    result = remove_capture("chatgpt", root=tmp_path)
    assert not result.ok
    assert "no capture seam" in result.error


def test_record_off_refuses_dir_for_a_home_scoped_harness(cli):
    """`--dir` names a PROJECT directory, which only Claude Code's seam has.
    Accepting it for a HOME-scoped harness and ignoring it would report work in
    a directory the installer never addresses.

    Mutation: drop the guard (the flag is silently ignored)."""
    result = cli("record", "off", "--harness", "codex", "--dir", ".")
    assert result.returncode != 0
    assert "Omit --dir" in result.stderr


def test_record_off_dir_reports_absolute_paths(cli, root):
    """`--dir` is accepted VERBATIM, so it must be RESOLVED before the report
    reaches the user: the `removed …` / `checked …` lines are what the user acts
    on ("move it aside", "re-run from anywhere"), and a relative one is true
    only from the cwd that happened to produce it.

    Mutation: drop `.resolve()` from the `project` derivation in `__main__.py` —
    every reported path echoes back as `projsub/...` and this REDs."""
    project = root / "projsub"
    project.mkdir()
    assert cli("record", "on", "--harness", "claude",
               "--dir", "projsub").returncode == 0

    removed = cli("record", "off", "--harness", "claude", "--dir", "projsub")
    assert removed.returncode == 0, removed.stderr
    removal_paths = []
    for line in removed.stdout.splitlines():
        line = line.strip()
        if not line.startswith("removed "):
            continue
        rest = line[len("removed "):]
        removal_paths.append(rest.split(" from ")[-1])
    assert removal_paths, f"the run reported what it removed; got:\n{removed.stdout}"
    for path in removal_paths:
        assert os.path.isabs(path), (
            f"`--dir` was relative and the report echoed a RELATIVE path ({path!r}) "
            f"— it is only true from this cwd; got:\n{removed.stdout}")

    # The no-op report carries the same paths, and it is the one a user copies
    # when a removal found nothing, so it gets the same pin.
    again = cli("record", "off", "--harness", "claude", "--dir", "projsub")
    checked_paths = [ln.split("checked ", 1)[1].split(" — ")[0]
                     for ln in again.stdout.splitlines() if "checked " in ln]
    assert checked_paths, f"the no-op report names the paths it checked; got:\n{again.stdout}"
    for path in checked_paths:
        assert os.path.isabs(path), (
            f"the `checked …` report must name an ABSOLUTE path ({path!r}); "
            f"got:\n{again.stdout}")


def test_record_is_not_on_the_mcp_surface():
    """Owner ruling (#14907): `record` is a shell verb, not an MCP tool — an
    agent must not be able to switch off the recorder that feeds it through its
    own tool surface.

    ⛔ Scoped to the VERB, not to the word: `tortoise_graph_set_recording` is
    the ORGANIZATION-wide switch (server-side, captures are refused) and
    `tortoise_record_decision` is a knowledge write — both are different acts
    and both stay. What must not exist is a per-machine recorder toggle.

    Mutation: add `record_on` / `record_off` (or any `*record_recording*`) to
    TOOL_REGISTRY."""
    from tortoise.tool_registry import TOOL_REGISTRY
    names = set(TOOL_REGISTRY) if isinstance(TOOL_REGISTRY, dict) else {
        getattr(t, "name", "") for t in TOOL_REGISTRY}
    forbidden = {n for n in names
                 if n.endswith(("record_on", "record_off", "record_toggle"))
                 or "recorder" in n.lower()}
    assert not forbidden, (
        f"no MCP tool may start/stop the recorder on this machine: "
        f"{sorted(forbidden)}")


def test_record_off_does_not_touch_the_read_hook_registration(root):
    """The per-turn READ hook (`volunteer-turn.sh`) is a separate registration
    on the same document, written by a separate installer. Stopping recording
    must not remove it — and must SAY it stayed.

    Mutation: remove every `UserPromptSubmit` registration, or claim the whole
    seam is gone."""
    read_hook = "/opt/tortoise/tortoise/claude-hooks/volunteer-turn.sh claude"
    _write_settings(root, {"hooks": {"UserPromptSubmit": [{
        "matcher": "",
        "hooks": [{"type": "command", "command": read_hook, "timeout": 30}],
    }]}})
    assert install_capture("claude", root=root).ok

    result = remove_capture("claude", root=root)
    assert result.ok, result.error
    after = _settings(root)
    assert after["hooks"]["UserPromptSubmit"] == [{
        "matcher": "",
        "hooks": [{"type": "command", "command": read_hook, "timeout": 30}],
    }], "the read hook is not the recorder — it must survive"


# ── a linked SEAM ROOT is refused, not followed (#14907) ────────────────
#
# `_symlink_escape` walks the components of a target UNDER the root it is
# given, so it structurally cannot see the root itself — when the target IS the
# root, its parts list is empty and the loop does not run. Removal therefore runs
# that guard at the INSTALLER's root (`_install_guard`) as well, which is what
# makes a symlinked ANCESTOR (`~/.pi/agent`, `~/.openclaw/extensions`) refuse.
# `_refuse_symlinked_root` covers the one case that genuinely differs from an
# install: an in-root LEAF link, which `_symlink_escape` deliberately ACCEPTS
# (right for a file `_atomic_bytes` replaces, wrong for a directory being
# deleted).
#
# MUTATIONS that must red these tests:
#   * OpenClaw: drop the `_refuse_symlinked_root(plugin_dir, …)` call → the
#     IN-ROOT link test below goes green on a through-the-link delete (an
#     out-of-root link is caught by the escape guard, which is why that shape
#     alone proves nothing about the leaf check).
#   * Pi: point `_remove_pi` back at the seam dir as its guard root → the
#     ancestor test deletes both extensions through a symlinked `~/.pi/agent`.


def test_pi_off_refuses_a_symlinked_extensions_root_and_deletes_nothing(home, tmp_path):
    assert install_capture("pi", home=home).ok
    extensions = home / ".pi" / "agent" / "extensions"
    elsewhere = tmp_path / "elsewhere"
    extensions.rename(elsewhere)
    extensions.symlink_to(elsewhere, target_is_directory=True)

    capture_ext = elsewhere / capture_install.PI_EXTENSION_NAME
    read_ext = elsewhere / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert capture_ext.is_file() and read_ext.is_file()

    result = remove_capture("pi", home=home)
    assert not result.ok, "a symlinked seam root must refuse, not follow"
    assert "symlink" in result.error
    assert capture_ext.is_file() and read_ext.is_file(), (
        "nothing may be deleted through the link — these are files the "
        "installer would have refused to write")


def test_openclaw_off_refuses_a_symlinked_plugin_dir_and_deletes_nothing(home):
    """The shape `_refuse_symlinked_root` exists for: an IN-ROOT leaf link.

    Linking the plugin dir to a path OUTSIDE `~/.openclaw` is caught by
    `_symlink_escape` (it escapes the guard root), so that shape alone proves
    nothing about the leaf check. Here the link points INSIDE the state dir,
    where the escape guard accepts it — only the leaf refusal prevents the
    delete going through the link.

    Mutation: drop `_refuse_symlinked_root(plugin_dir, …)` → this returns ok,
    deletes the plugin files through the link and rewrites `openclaw.json`.
    """
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(json.dumps(
        {"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    in_root = state / "extensions" / "a-copy-of-the-plugin"
    plugin_dir.rename(in_root)
    plugin_dir.symlink_to(in_root, target_is_directory=True)

    entry = in_root / capture_install.OPENCLAW_ENTRY_NAME
    assert entry.is_file()
    before = (state / "openclaw.json").read_text()

    result = remove_capture("openclaw", home=home)
    assert not result.ok, "a symlinked plugin dir must refuse, not follow"
    assert "symlink" in result.error
    assert entry.is_file(), (
        "nothing may be deleted through the link — and the failure must not "
        "be reported as the directory being non-empty")
    assert (state / "openclaw.json").read_text() == before, (
        "the enablement must not be rewritten when the removal refuses")


def test_pi_off_refuses_a_symlinked_seam_ANCESTOR_and_deletes_nothing(home, tmp_path):
    """The leaf check is not enough: `~/.pi/agent` sits ABOVE the seam dir, so a
    guard rooted at the seam dir cannot see it, while the INSTALLER (rooted at
    the home, making it an intermediate component) refuses the same tree. One
    component up is exactly where the two verbs used to disagree.

    Mutation: guard with `root_dir` (the seam dir) instead of
    `_install_guard()`'s root — `off` then reports success and deletes both
    extensions inside the link's target, which install refuses to write."""
    assert install_capture("pi", home=home).ok
    agent_dir = home / ".pi" / "agent"
    elsewhere = tmp_path / "elsewhere-agent"
    agent_dir.rename(elsewhere)
    agent_dir.symlink_to(elsewhere, target_is_directory=True)

    extensions = elsewhere / "extensions"
    capture_ext = extensions / capture_install.PI_EXTENSION_NAME
    read_ext = extensions / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert capture_ext.is_file() and read_ext.is_file()

    result = remove_capture("pi", home=home)
    assert not result.ok, "a symlinked ancestor must refuse, not follow"
    assert capture_ext.is_file() and read_ext.is_file(), (
        "nothing may be deleted through the link — install refuses this shape")


def test_openclaw_off_refuses_a_symlinked_extensions_ancestor(home, tmp_path):
    """Same shape one component up from the plugin dir: `~/.openclaw/extensions`
    is above the plugin dir, so OpenClaw's own root check cannot see it and the
    parent-component check at the installer's root is what refuses it."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(json.dumps(
        {"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    extensions = state / "extensions"
    elsewhere = tmp_path / "elsewhere-extensions"
    extensions.rename(elsewhere)
    extensions.symlink_to(elsewhere, target_is_directory=True)

    entry = elsewhere / "tortoise" / capture_install.OPENCLAW_ENTRY_NAME
    assert entry.is_file()
    before = (state / "openclaw.json").read_text()

    result = remove_capture("openclaw", home=home)
    assert not result.ok, "a symlinked ancestor must refuse, not follow"
    assert entry.is_file(), "nothing may be deleted through the link"
    assert (state / "openclaw.json").read_text() == before, (
        "the enablement must not be rewritten when the removal refuses")


# ── the tool's own `.bak` is inert, so `off` stays idempotent ───────────


def test_openclaw_off_keeps_its_own_bak_and_the_next_off_is_a_no_op(home):
    """A locally edited plugin file is preserved as `<name>.bak` INSIDE the
    plugin directory, and the directory is deliberately left standing while
    that backup lives there. The SECOND `record off` therefore meets a file the
    tool itself wrote — and must SKIP it, not refuse it.

    Before this fix pass 1 refused any name it did not ship, so the second run
    exited non-zero and told the user to "move that file out and re-run" — a
    file the tool had just created — breaking the verb's declarative/idempotent
    contract on the one path where a backup exists.

    Mutation: `_is_own_backup_name` returns False for `<shipped>.bak` (the
    second run refuses), or the `.bak` is deleted (the user's only copy of the
    edit goes).
    """
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(json.dumps(
        {"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    entry = plugin_dir / capture_install.OPENCLAW_ENTRY_NAME
    entry.write_text(entry.read_text(encoding="utf-8") + "// local tweak\n",
                     encoding="utf-8")

    first = remove_capture("openclaw", home=home)
    assert first.ok, first.error
    left = sorted(p.name for p in plugin_dir.iterdir())
    assert left == [f"{capture_install.OPENCLAW_ENTRY_NAME}.bak"], (
        f"the edited artifact must survive as exactly one .bak, got {left}")
    backup = plugin_dir / left[0]
    backup_bytes = backup.read_bytes()

    second = remove_capture("openclaw", home=home)
    assert second.ok, (
        "the second `off` must be a no-op, not a refusal about the tool's own "
        f"backup — got: {second.error}")
    assert second.changed is False
    assert backup.read_bytes() == backup_bytes, (
        "the backup is the user's only copy of the edit and must survive a "
        "second removal")


# ── the declarative no-op must survive an ALREADY-EMPTY config block ─────


def test_openclaw_off_leaves_a_preexisting_empty_plugins_object_alone(home):
    """`remove_openclaw_plugin` prunes `plugins` only when it removed OUR entry.

    An `{"plugins": {}}` with nothing of ours in it is the DECLARATIVE no-op:
    the caller compares the serialised document, so pruning it here reports
    "disabled the tortoise plugin" for a change that did not happen, and
    rewrites the user's config on a run that removed nothing.

    Mutation: move the `del data["plugins"]` back outside the `removed_ours`
    guard — the document then changes and `changed` flips to True."""
    state = home / ".openclaw"
    state.mkdir()
    settings = state / "openclaw.json"
    settings.write_text(json.dumps({"plugins": {}}, indent=2) + "\n")
    before = settings.read_text()

    result = remove_capture("openclaw", home=home)
    assert result.ok, result.error
    assert result.changed is False, (
        "nothing of ours was present, so this is a no-op, not a change")
    assert settings.read_text() == before, (
        "an empty `plugins` object we did not create must survive")


# ── the CLI's post-removal accounting is DERIVED, not asserted ───────────


def test_pi_off_says_the_read_extension_was_not_installed_when_it_was_not(
        cli, home):
    """`record off --harness pi` must not claim a removal that did not happen.

    A capture-only Pi install (`introduce_read_seam=False` — exactly what
    `hooks upgrade` writes) has no `tortoise-volunteer.ts`, and
    `_remove_artifact_seam` skips absent artifacts. The sentence is therefore
    conditioned on the artifact appearing in `result.actions` rather than on the
    harness name; asserting it from the name would also tell the user to run
    `record on`, which re-installs the exposure `install --uninstall` removed.

    Mutation: drop the `any(read_name in action …)` gate — the "Also removed"
    sentence prints over a capture-only install."""
    extensions = home / ".pi" / "agent" / "extensions"
    extensions.mkdir(parents=True)
    assert install_capture("pi", home=home, introduce_read_seam=False).ok
    capture_ext = extensions / capture_install.PI_EXTENSION_NAME
    read_ext = extensions / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert capture_ext.is_file()
    assert not read_ext.exists(), "capture-only install must not write the read half"

    result = cli("record", "off", "--harness", "pi")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "Also removed" not in combined, (
        "the read extension was never installed — claiming it was removed is "
        "the false half of the accounting")
    assert "not installed here" in combined
    assert not capture_ext.exists()


def test_pi_off_says_the_read_extension_went_when_it_did(cli, home):
    """The other side of the same gate, so the sentence cannot be dropped
    entirely (which would leave a user's memory injection gone and unmentioned)."""
    assert install_capture("pi", home=home).ok
    read_ext = home / ".pi" / "agent" / "extensions" / capture_install.PI_VOLUNTEER_EXTENSION_NAME
    assert read_ext.is_file()

    result = cli("record", "off", "--harness", "pi")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    # Scoped to the SENTENCE, for the reason the Cursor twin records: the action
    # echo (`removed …/tortoise-volunteer.ts`) satisfies a match against all the
    # output even when the sentence names a different artifact, so an unscoped
    # assertion pins nothing about what the user is told.
    accounting = [ln for ln in result.stdout.splitlines()
                  if ln.startswith("Also removed")]
    assert accounting, (
        "the read extension was here and went — the run must say so: " + combined)
    assert "tortoise-volunteer.ts" in accounting[0], (
        f"the sentence must name the extension that went; got: {accounting[0]}")
    assert not read_ext.exists()


def test_cursor_off_does_not_claim_the_read_half_on_a_capture_only_install(
        cli, home):
    """A Cursor install predating #2122 has only the `sessionEnd` half, and
    `_remove_hook_seam` skips absent artifacts — so the "Also removed: … READ
    half" sentence must be derived from what was actually removed, not from the
    harness name. Claiming it over a capture-only install tells the user a
    removal happened that did not, and points them at `record on`, which would
    INSTALL a memory-injection seam they never had.

    Mutation: print the cursor sentence unconditionally — it then fires here."""
    layout = hook_install.get_layout("cursor")
    assert install_capture("cursor", home=home).ok
    start_spec = next(s for s in layout.scripts if s.event == "sessionStart")
    start_script = home / ".cursor" / "hooks" / start_spec.name
    # Peel the install back to its pre-#2122 shape: the read half gone, the
    # capture half and its registration intact.
    start_script.unlink()
    assert not start_script.exists()

    result = cli("record", "off", "--harness", "cursor")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "Also removed" not in combined, (
        "the read half was not installed — claiming it was removed is false, "
        "and the advice would install a seam the user never had")
    assert "not installed here" in combined


def test_cursor_off_does_not_claim_the_recorder_went_when_none_did(
        cli, home):
    """The else-arm of the per-seam accounting must not assert the OTHER half
    of the run (#14935 review round 7, P2 — measured on the real CLI).

    `record off --harness cursor` on a box whose two hook scripts are already
    gone still writes the registration subtraction, so `changed` is true while
    nothing was deleted: the report prints "no recorder files were present to
    remove" and then, from the accounting arm, "so only the recorder was
    removed" — two contradictory sentences in one report. The clause was a
    hardcoded literal; `changed_artifacts` is the derived answer to "what did
    this run REMOVE" and is what the sentence above already reads.

    Mutation: drop the `result.changed_artifacts` condition (restore the
    unconditional "so only the recorder was removed") -> REDs here."""
    assert install_capture("cursor", home=home).ok
    cursor_layout = hook_install.get_layout("cursor")
    cursor_root = hook_install.default_root(cursor_layout, home)
    for spec in cursor_layout.scripts:
        (cursor_root / cursor_layout.hooks_dir / spec.name).unlink()

    result = cli("record", "off", "--harness", "cursor")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "no recorder files were present" in combined, (
        "precondition: nothing was unlinked, so the report says so")
    assert "only the recorder was removed" not in combined, (
        "no recorder file was removed in this run — the accounting arm must "
        f"not claim one was; got:\n{combined}")


def test_cursor_off_says_the_read_half_went_when_it_did(cli, home):
    """The POSITIVE polarity of the Cursor derivation (#14935 review round 5).

    Its sibling above pins the fail-dangerous direction (a capture-only install
    must not be told the read half went). This one pins the other side, for the
    same reason the Pi pair does: with only the negative arm covered, a refactor
    of the action strings (`removed {dst}`) or of the substring match would flip
    every REAL Cursor `record off` onto the else-arm — telling a user whose
    memory-injection seam was just deleted that it "was not installed here" —
    and the suite would stay green.

    Mutation: make the derivation never match an action (the sentence then never
    prints, and this REDs while the negative test still passes)."""
    layout = hook_install.get_layout("cursor")
    assert install_capture("cursor", home=home).ok
    start_name = next(s.name for s in layout.scripts
                      if s.name.endswith("session-start.sh"))
    root = hook_install.default_root(layout, home)
    start_script = root / layout.hooks_dir / start_name
    assert start_script.is_file(), "precondition: the full two-half install landed"

    result = cli("record", "off", "--harness", "cursor")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    # ⛔ SCOPE THE ASSERTIONS TO THE SENTENCE ITSELF (#14935 review round 6).
    # `combined` also carries the `removed <path>` action echo, so asserting the
    # script name against all the output passes even when the sentence names the
    # WRONG script — verified by mutation: printing `session-end.sh` in the
    # sentence left this green. The line is what a user reads, so the line is
    # what is asserted.
    accounting = [ln for ln in result.stdout.splitlines()
                  if ln.startswith("Also removed")]
    assert accounting, (
        "the read half WAS here and was removed — the run must say so, or the "
        f"user's memory injection disappears unmentioned; got:\n{combined}")
    assert "Also removed" in combined
    assert start_script.name in accounting[0], (
        f"the sentence must name the script that actually went; got: {accounting[0]}")
    assert not start_script.exists()


def test_openclaw_off_says_the_read_half_went_when_it_did(cli, home):
    """OpenClaw's read half is a hook INSIDE the plugin entry the removal takes.

    Its seam is a plugin DIRECTORY, and the per-turn memory injection is
    `before_prompt_build` -> `prependContext` in the same shipped `index.mjs`
    that `_remove_openclaw` unlinks. So a real `record off --harness openclaw`
    takes the injection with the recorder, and the user must be TOLD — the
    blanket "Left in place" sentence alone would leave a memory read seam gone
    and unmentioned, which is the mis-report this accounting exists to prevent
    (#14935 review round 7, P1).

    Mutation: drop the `elif harness == "openclaw"` arm — a removed plugin
    directory then reports only what was LEFT in place."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(
        json.dumps({"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    assert plugin_dir.is_dir(), "precondition: the plugin directory landed"

    result = cli("record", "off", "--harness", "openclaw")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    # SCOPE to the sentence, for the reason the Pi/Cursor twins record: the
    # action echo also names the directory, so an unscoped match pins nothing.
    accounting = [ln for ln in result.stdout.splitlines()
                  if ln.startswith("Also removed")]
    assert accounting, (
        "the plugin directory (and the injection inside it) went — the run "
        f"must say so; got:\n{combined}")
    assert "before_prompt_build" in accounting[0], (
        "the sentence must name the hook that went with the plugin; got: "
        f"{accounting[0]}")
    assert not plugin_dir.exists()


def test_openclaw_off_does_not_claim_the_read_half_when_the_plugin_was_absent(
        cli, home):
    """The other polarity: an enablement-only removal must not claim the read
    half went.

    A box whose plugin directory is already gone still has our
    `plugins.entries.tortoise` block, so `remove_capture` reports `changed` —
    but nothing was unlinked, so no injection went. Asserting the sentence from
    the harness NAME would tell that user an injection was removed and point
    them at `record on`, which would INSTALL a seam they do not have; the arm is
    derived from `result.actions` for exactly that reason.

    Mutation: print the OpenClaw sentence unconditionally, or derive it from
    `changed` rather than from the removed directory."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(
        json.dumps({"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    # Peel the install back to "enablement present, plugin gone": remove every
    # file the install wrote, then the (now empty) directory itself.
    for path in sorted(plugin_dir.iterdir()):
        path.unlink()
    plugin_dir.rmdir()
    assert not plugin_dir.exists()

    result = cli("record", "off", "--harness", "openclaw")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "Also removed" not in combined, (
        "no plugin was present, so no read half was removed — claiming it is "
        "the false direction of the accounting")
    assert "not installed here" in combined


def test_openclaw_off_does_not_mistake_a_leftover_file_for_the_read_half(
        cli, home):
    """#14935 review round 8 (P2): the ARM keyed on the plugin DIRECTORY.

    Its predicate was `plugin_dir in str(action)`, which every `removed <file
    inside the dir>` action satisfies AND the `removed <dir>` / `left <dir> in
    place` actions satisfy too. So a box where `index.mjs` — the entry that
    carries `before_prompt_build` — had already been deleted, with a README left
    behind, was told the memory-injection half "went with the recorder" in a run
    that deleted only a README. The honest predicate is the ENTRY FILE, the same
    way the Cursor and Pi arms key on their artifact's name.

    Mutation: restore `any(plugin_dir in str(action) …)` -> REDs here."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(
        json.dumps({"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    entry = plugin_dir / capture_install.OPENCLAW_ENTRY_NAME
    assert entry.is_file(), "precondition: the plugin entry landed"
    entry.unlink()
    leftovers = sorted(p.name for p in plugin_dir.iterdir())
    assert leftovers, "precondition: the install left files beside the entry"

    result = cli("record", "off", "--harness", "openclaw")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert not entry.exists()
    assert "Also removed" not in combined, (
        "the entry carrying the read half was never on disk, so no read half "
        f"was removed — the arm must key on the entry, not the directory; got:"
        f"\n{combined}")
    assert "the recorder was removed" not in combined, (
        "only data files were unlinked — `index.mjs` (the recorder artifact) "
        "was never on disk, so the union is not the recorder set; got:"
        f"\n{combined}")
    assert "only the per-turn read half was" not in combined, (
        "OpenClaw's read half lives INSIDE the plugin entry, which was absent "
        "— a data-file-only run removed no read half, and the arm below says "
        f"so; got:\n{combined}")
    assert "what went was not the recorder" in combined, (
        "the sentence must name what actually went rather than a half this "
        f"seam does not have; got:\n{combined}")


def test_cursor_off_does_not_call_the_read_half_the_recorder(cli, home):
    """#14935 review round 8 (P2): `changed_artifacts` is the UNION over the
    seam, and "the recorder was removed" is a claim about the recorder alone.

    A Cursor box whose recorder script is already gone while the injection half
    is still installed removes exactly one artifact — `session-start.sh` — and
    the report said "the recorder was removed" over it. The recorder set is the
    removed artifacts minus the account's read-half names
    (`read_half_artifact_names`), derived from the layout.

    Mutation: key the sentence on `result.changed_artifacts` (the union) -> REDs
    here, and the sibling "read half absent, recorder present" row still passes,
    which is what makes this row the missing polarity."""
    layout = hook_install.get_layout("cursor")
    assert install_capture("cursor", home=home).ok
    root = hook_install.default_root(layout, home)
    read_spec = next(s for s in layout.scripts if s.event == "sessionStart")
    recorder_spec = next(s for s in layout.scripts if s.event != "sessionStart")
    (root / layout.hooks_dir / recorder_spec.name).unlink()
    assert (root / layout.hooks_dir / read_spec.name).is_file()

    result = cli("record", "off", "--harness", "cursor")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "Also removed: the per-turn memory READ half" in combined, (
        "the read half WAS here and went — the accounting must still say so")
    assert "the recorder was removed" not in combined, (
        "no recorder file was unlinked in this run (the read half is not the "
        f"recorder); got:\n{combined}")
    assert "only the per-turn read half was" in combined, (
        "the sentence must name what actually went; got:\n" + combined)
    assert "so it went with it" not in combined, (
        "the recorder script was NOT on disk, so the read half did not 'go "
        f"with' anything — only the cause is false; got:\n{combined}")
    assert "the recorder itself was already gone here" in combined, (
        "the accounting arm must say which half was actually absent; got:\n"
        + combined)
    # ⛔ AND `record on` REALLY DOES PUT BOTH BACK (#14935 review round 10):
    # the install path introduces the read seam by default, so the consequence
    # is true even when the cause was not — the fix drops the cause, never the
    # remedy.
    assert "to put both back" in combined, (
        "`record on` reinstalls the recorder AND the read half, so the advice "
        f"is the true consequence here; got:\n{combined}")

    # The Pi seam has the same two-artifact shape, so it is driven here too:
    # recorder extension gone, read extension still installed.
    assert install_capture("pi", home=home).ok
    extensions = home / ".pi" / "agent" / "extensions"
    (extensions / capture_install.PI_EXTENSION_NAME).unlink()
    assert (extensions / capture_install.PI_VOLUNTEER_EXTENSION_NAME).is_file()
    result = cli("record", "off", "--harness", "pi")
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "the recorder was removed" not in combined, (
        f"the recorder extension was already gone; got:\n{combined}")
    assert "the recorder itself was already gone here" in combined, (
        "the Pi arm carries the same causal clause — it must follow the same "
        f"derivation; got:\n{combined}")
    # ⛔ THE PI LEG PINS ALL THREE PROPERTIES, not just the marker (#14935
    # review round 8, P2): the round-9 Pi sentence this commit replaces ALSO
    # contained "the recorder itself was already gone here", so that marker alone
    # let the reverted sentence back in green. The cause and the remedy are
    # asserted against the PI output, not the Cursor run's.
    assert "so it went with it" not in combined, (
        "the recorder extension was NOT on disk, so nothing was 'gone with'; "
        f"got:\n{combined}")
    assert "to put both back" in combined, (
        "`record on --harness pi` reinstalls the capture extension AND "
        f"tortoise-volunteer.ts, so the remedy is true; got:\n{combined}")


# ── The delete gate: PROOF of authorship, never a body sniff ─────────────


def test_a_marked_local_edit_is_still_ours_and_still_removed(cli, root):
    """The other polarity of the marker gate: the marker survives a user's EDIT
    (that is what `_backup_before_remove` documents), so an edited artifact is
    still provably ours and `off` still takes it back — after keeping a copy.

    A gate that demanded byte-identity alone would refuse an edited artifact
    and leave a Tortoise hook loaded after the user asked recording to stop.

    Mutation: require byte-identity only (drop the marker arm) — this REDs on
    the return code and on the script surviving the removal."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    hooks = root / ".claude" / "hooks"
    script = hooks / "session-end.sh"
    shipped = script.read_text(encoding="utf-8")
    edited = shipped + "\n# the user's own tweak\n"
    script.write_text(edited, encoding="utf-8")

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 0, result.stderr
    assert not script.exists(), "an edited artifact is still ours to remove"
    assert script.with_name("session-end.sh.bak").read_text(
        encoding="utf-8") == edited, "the edit is preserved, not destroyed"


def test_openclaw_off_does_not_say_the_recorder_was_removed_when_none_was(
        cli, home):
    """⛔ `changed` IS THE UNION, and the run may have written only the
    ENABLEMENT.

    An OpenClaw box whose plugin directory is already gone still carries our
    `plugins.entries.tortoise`, so `remove_capture` reports `changed` and
    unlinks nothing. `record off` keyed its success sentence on `changed`, so
    that user was told "the recorder was removed" about files that were not on
    disk — the same mis-report the per-harness accounting exists to prevent,
    in the other direction.

    Mutation: key the sentence on `result.changed` again (or on
    `result.actions` being non-empty, since the enablement write appends an
    action) — this REDs on the false sentence."""
    state = home / ".openclaw"
    state.mkdir()
    (state / "openclaw.json").write_text(
        json.dumps({"plugins": {"entries": {}}}, indent=2) + "\n")
    assert install_capture("openclaw", home=home).ok
    plugin_dir = state / "extensions" / "tortoise"
    for path in sorted(plugin_dir.iterdir()):
        path.unlink()
    plugin_dir.rmdir()

    result = cli("record", "off", "--harness", "openclaw")

    assert result.returncode == 0, result.stderr
    assert "the recorder was removed" not in result.stdout, (
        "nothing was unlinked, so the sentence must not say the recorder went; "
        f"got:\n{result.stdout}")
    assert "no recorder files were present" in result.stdout, result.stdout
    assert "so only the recorder was removed" not in result.stdout, (
        "the accounting arm must not re-assert the removal the sentence just "
        f"declined to claim; got:\n{result.stdout}")


def test_a_removal_that_dies_mid_pass_still_reports_the_writes_that_landed(
        root, monkeypatch):
    """#10241, which this module states in `InstallResult` and the CLI relies on
    ("actions print BEFORE any failure line").

    Pass 2 writes the registration document BEFORE it unlinks the scripts, so a
    failure between the two has already changed the user's settings file. A
    catch-all that returned a FRESH result would hide that write, and the user
    told FAILED could not find what changed.

    Mutation: drop the `actions` threading into `_remove_failed` (return a fresh
    `InstallResult` from the catch-all) — this REDs on the empty action list."""
    assert install_capture("claude", root=root).ok
    real_unlink = capture_install._unlink_artifact

    def boom(dst, *, dry_run, actions):
        raise RuntimeError("injected mid-removal fault")

    monkeypatch.setattr(capture_install, "_unlink_artifact", boom)
    result = remove_capture("claude", root=root)
    monkeypatch.setattr(capture_install, "_unlink_artifact", real_unlink)

    assert not result.ok and "injected mid-removal fault" in result.error
    assert result.changed is True, (
        "the settings write landed, so the result must say something changed")
    assert any("registration(s) from" in action for action in result.actions), (
        "the landed registration write must be rendered; got "
        f"{result.actions}")


def test_a_backup_refusal_in_pass_two_does_not_claim_the_run_was_a_no_op(
        root, monkeypatch):
    """#14935 review (P2): the refusal must not assert a state it cannot know.

    `_backup_before_remove` is reached only AFTER pass 2 has written the
    registration document, so when the backup write itself fails the user has
    already lost the registrations while the old message ended "nothing was
    removed" — printing that on stderr in the same run whose stdout reported
    "removed 3 registration(s) from …/settings.json". The half-removal shape
    the two-pass contract exists to prevent, reported as a no-op.

    Mutation: restore the "nothing was removed" clause in
    `_backup_before_remove` -> this REDs."""
    assert install_capture("claude", root=root).ok
    # A LOCAL edit is what makes the backup path reachable: the shipped bytes
    # differ, while the authorship marker keeps it provably ours.
    script = root / ".claude" / "hooks" / "session-start.sh"
    script.write_text(script.read_text(encoding="utf-8") + "\n# local edit\n",
                      encoding="utf-8")
    real_atomic = capture_install._atomic_bytes

    def refuse_the_backup(dst, data, mode):
        if str(dst).endswith(".bak"):
            raise OSError(13, "Permission denied")
        return real_atomic(dst, data, mode)

    monkeypatch.setattr(capture_install, "_atomic_bytes", refuse_the_backup)
    result = remove_capture("claude", root=root)
    monkeypatch.setattr(capture_install, "_atomic_bytes", real_atomic)

    assert not result.ok, "a backup that cannot be written must fail closed"
    assert "cannot preserve the local edits" in result.error
    assert "nothing was removed" not in result.error, (
        "pass 2 already wrote the registration document, so the refusal must "
        f"not claim the whole run was a no-op; got: {result.error}")
    assert any("registration(s) from" in action for action in result.actions), (
        "the landed registration write must still be rendered; got "
        f"{result.actions}")


# ── The POSITIVE polarity of the removal sentence ───────────────────────
# `changed` is the union and `changed_artifacts` is "what did this run
# REMOVE". Only the negative direction (a config-only run must not claim a
# removal) was pinned, so DROPPING the population of `changed_artifacts` from
# a removal path left every suite green while `record off` told a user who
# just lost three scripts "no recorder files were present to remove"
# (#14935 review). One test per removal shape, because each shape is a
# separate population site.


def test_claude_off_says_the_recorder_was_removed_when_one_was(cli, root):
    """The hook seam (`_remove_hook_seam`) must populate `changed_artifacts`,
    and the sentence must follow it.

    Mutation: drop `changed_artifacts=tuple(removed)` from `_remove_hook_seam`
    — the run still exits 0 with the hooks dir empty, but the user is told
    "no recorder files were present to remove" and this REDs."""
    assert cli("record", "on", "--harness", "claude").returncode == 0

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 0, result.stderr
    assert "the recorder was removed" in result.stdout, (
        "three scripts were unlinked, so the sentence must say the recorder "
        f"went; got:\n{result.stdout}")
    assert "no recorder files were present" not in result.stdout
    assert not (root / ".claude" / "hooks" / "session-end.sh").exists(), (
        "precondition for the sentence above: the artifact really went")


def test_pi_off_says_the_recorder_was_removed_when_one_was(cli, home):
    """The non-shell (artifact) seam (`_remove_artifact_seam`) is a SECOND
    population site, so it gets its own assertion — a single site's coverage
    would not have caught this one being omitted.

    Mutation: drop `changed_artifacts=tuple(removed)` from
    `_remove_artifact_seam` — the sentence claims nothing was present."""
    assert cli("record", "on", "--harness", "pi").returncode == 0

    result = cli("record", "off", "--harness", "pi")

    assert result.returncode == 0, result.stderr
    assert "the recorder was removed" in result.stdout, (
        f"the Pi extensions were unlinked; got:\n{result.stdout}")
    assert "no recorder files were present" not in result.stdout


def test_openclaw_off_says_the_recorder_was_removed_when_one_was(cli, home):
    """The OpenClaw seam (`_remove_openclaw`) is the third site, and the one the
    false sentence was observed on: it writes the enablement document as well,
    so it is also the seam where `changed` and `changed_artifacts` diverge.

    Mutation: drop `changed_artifacts=tuple(removed)` from `_remove_openclaw`."""
    assert cli("record", "on", "--harness", "openclaw").returncode == 0
    plugin_dir = home / ".openclaw" / "extensions" / "tortoise"
    assert plugin_dir.is_dir(), "precondition: the plugin dir was installed"

    result = cli("record", "off", "--harness", "openclaw")

    assert result.returncode == 0, result.stderr
    assert "the recorder was removed" in result.stdout, (
        f"the plugin directory was removed; got:\n{result.stdout}")
    assert "no recorder files were present" not in result.stdout
    assert not plugin_dir.exists()


# ── The refusal MESSAGE: what it may and may not claim ──────────────────


def test_the_refusal_prescribes_no_command_at_all(cli, root):
    """The refusal must not prescribe a command it cannot scope.

    `_remove_hook_seam` is reached with the PROJECT root (`record off --dir`),
    so a printed `tortoise record on --harness claude` would write into the
    caller's cwd when the user runs the refusal's own advice from elsewhere —
    leaving the project unmarked and a recorder installed where they did not ask
    for one (measured: the loop is unbreakable, every `off --dir` re-refuses).
    And `record on` is not inert: for Cursor and Pi it also installs the
    per-turn READ half, which `__main__` already records as a reason not to
    point a pre-#2122 install at it.

    So the message prescribes NO command and describes NO re-install shape: it
    gives the diagnosis and the escape that is true for every seam. Every
    candidate command is wrong (`record on` and `hooks status` both default to
    the cwd; `hooks status` also cannot see an OpenClaw DATA file), and every
    description of the re-install is wrong for some seam (only claude is
    cwd-scoped, and only `install`, not `record on`, merges claude's read half).

    Mutation: restore ANY printed command as the remedy — the banned loop REDs,
    and the list names every verb, not just the three first catalogued
    (`install` included: it is the wording `hook_install` already uses for the
    neighbouring population, and for Cursor/Pi it also writes the read half);
    promise a re-install (the installer REFUSES to replace a foreign file, so
    the promise is impossible on every seam — measured `off` refuse, `install`
    refuse, `off` refuse again) — the banned loop REDs; drop the
    diagnosis/escape and the first assert does."""
    assert cli("record", "on", "--harness", "claude").returncode == 0
    hooks = root / ".claude" / "hooks"
    mine = hooks / "session-end.sh"
    mine.write_text("#!/bin/sh\nexport TORTOISE_API_KEY=abc\nmy-tool\n",
                    encoding="utf-8")

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 1
    assert "BEFORE the marker generation" in result.stderr, (
        "the refusal states WHY a genuine Tortoise artifact can be refused; "
        f"got:\n{result.stderr}")
    assert "move it aside yourself and re-run" in result.stderr, (
        "the refusal carries the escape that is true for every seam; got:\n"
        f"{result.stderr}")
    for banned in ("re-install", "reinstall", "install", "current directory",
                   "read half"):
        assert banned not in result.stderr, (
            f"the message may not promise a RE-INSTALL (`{banned}`): for a "
            "genuinely foreign file the installer refuses to replace it, so the "
            "promise is impossible on every seam — and describing its shape is "
            "wrong somewhere too (only claude is cwd-scoped, and `record on` "
            f"does not add claude's read half); got:\n{result.stderr}")
    for banned in ("record on", "hooks status", "hooks upgrade", "install"):
        assert banned not in result.stderr, (
            f"the refusal may not prescribe `{banned}`: every candidate is "
            "scope-blind (it defaults to the caller's cwd) and `record on` "
            f"also writes the read half; got:\n{result.stderr}")
    assert str(mine) in result.stderr
    assert mine.read_text(encoding="utf-8").endswith("my-tool\n")


@pytest.mark.parametrize("name", ["openclaw.plugin.json", "README.md"])
def test_openclaw_off_refuses_a_locally_edited_data_file(home, name):
    """The OpenClaw plugin dir holds files the version MARKER DOES NOT LIVE IN.

    `_removal_refusal` runs over every file in the directory. Two shipped
    payloads — `openclaw.plugin.json` and `README.md` — carry NO marker in the
    bytes we ship (measured: `read_hook_version` is None for both), so for them
    authorship IS byte-equality: a local edit is refused, not absorbed. The
    refusal may then not imply the file is from an older generation, because no
    pre-marker generation of those payloads exists — the cause is the edit.
    Refusing is the fail-closed direction and the message offers the way out;
    this pins BOTH, because the alternative — deleting a file the user edited
    because its bytes differ — is the P0 this gate exists to prevent.

    Parametrised over BOTH payloads because the clause's discriminator is the
    shipped BYTES, not a suffix: a `.md` passes any "is it JSON?" test and would
    still be told a pre-marker generation exists (#14935 review, P3).

    Mutation: let a byte-different data file through `_removal_refusal` (or key
    authorship on the directory) — the user's edit is deleted and this REDs;
    decide the clause on the SUFFIX instead of the shipped bytes — the README
    case REDs the absence assert."""
    assert install_capture("openclaw", home=home).ok
    plugin_dir = home / ".openclaw" / "extensions" / "tortoise"
    data_file = plugin_dir / name
    assert data_file.is_file(), f"precondition: {name} is a shipped payload"
    if name.endswith(".json"):
        mine = json.loads(data_file.read_text(encoding="utf-8"))
        mine["userNote"] = "my own note"
        data_file.write_text(json.dumps(mine, indent=2) + "\n", encoding="utf-8")
    else:
        data_file.write_text(
            data_file.read_text(encoding="utf-8") + "\nmy own note\n",
            encoding="utf-8")
    edited = data_file.read_text(encoding="utf-8")

    result = remove_capture("openclaw", home=home)

    assert not result.ok, "an edited data file is not provably ours"
    assert "Refusing" in result.error and str(data_file) in result.error
    assert "BEFORE the marker generation" not in result.error, (
        f"this shipped payload ({name}) carries NO marker, so there is no "
        "pre-marker generation of it to blame — the cause is the local edit. "
        "Claiming otherwise invents a provenance the artifact cannot have, and "
        "this test's own contract says the refusal must not imply the file is "
        "from an older generation. Mutation: restore the unconditional "
        f"pre-marker clause; got:\n{result.error}")
    for banned in ("record on", "hooks status", "hooks upgrade", "install"):
        assert banned not in result.error, (
            f"the message may not prescribe `{banned}` — `hooks status` grades "
            "only the seam's INSTALL NAME, so it reports this file's directory "
            "as current and never mentions the file")
    assert "move it aside yourself and re-run" in result.error, (
        "and it must still leave a way out")
    assert data_file.read_text(encoding="utf-8") == edited, (
        "the user's edit is untouched")
    assert (plugin_dir / "index.mjs").is_file(), (
        "a refusal on the third target removes nothing — pass 1 runs first")


# ── Claude/Codex: the read hook the removal never touches is MEASURED ────
#
# ``record off`` never removes Claude's and Codex's per-turn READ hook — it is a
# SEPARATE registration written by ``tortoise install <harness>``, not by
# ``record on`` — so it is the one arm whose sentence cannot be derived from what
# the run removed. Until #14935 review cycle 3 the sentence was derived from the
# HARNESS NAME instead, which is false on the ordinary box: measured, ``record
# on`` writes ``session-start|end|turn.sh`` and nothing else, so a user who never
# ran ``install`` was told an injection survived when none had ever existed.
#
# MUTATIONS that must red these tests:
#   * print the "Also left in place" sentence unconditionally again → the
#     capture-only test REDs;
#   * stop reading the document (return None/False always) → the positive test
#     REDs on a registered read hook;
#   * key the answer on the harness name inside ``read_hook_registered`` → the
#     positive and negative arms both go stale, and the codex-over-HOME test
#     REDs (the READ seam is project-scoped even though the CAPTURE seam is not).


def test_claude_off_does_not_claim_the_read_hook_on_a_capture_only_install(
        cli, root):
    """``record on`` writes the capture scripts only; ``record off`` must not
    then tell the user a memory-injection hook was left running.

    Mutation: restore the harness-name derivation — this REDs."""
    assert install_capture("claude", root=root).ok
    assert not (root / ".claude" / "settings.json").read_text(
        encoding="utf-8").__contains__("volunteer-turn.sh"), (
        "precondition: `record on` registers no read hook")

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 0, result.stderr
    accounting = [ln for ln in result.stdout.splitlines()
                  if "per-turn memory READ hook" in ln]
    assert accounting, f"the run must account for the read half; got:\n{result.stdout}"
    assert "Also left in place" not in accounting[0], (
        "no READ hook was ever registered here — claiming one survives is a "
        f"false statement about the user's machine; got: {accounting[0]}")
    assert "was not registered in" in accounting[0]


def test_claude_off_says_the_read_hook_stayed_when_it_did(cli, root):
    """The POSITIVE polarity of the same measurement: a registered read hook IS
    left in place, and the sentence must say so — the separation between "stop
    recording" and "disconnect Tortoise" is the whole point of the verb.

    Mutation: never report the read half (return early / drop the arm) — this
    REDs while the negative test above stays green."""
    read_hook = "/opt/tortoise/tortoise/claude-hooks/volunteer-turn.sh claude"
    _write_settings(root, {"hooks": {"UserPromptSubmit": [{
        "matcher": "",
        "hooks": [{"type": "command", "command": read_hook, "timeout": 30}],
    }]}})
    assert install_capture("claude", root=root).ok

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 0, result.stderr
    accounting = [ln for ln in result.stdout.splitlines()
                  if ln.startswith("Also left in place")]
    assert accounting, (
        "the READ hook is registered and survives — the user must be told, "
        f"or their memory injection disappears unmentioned; got:\n{result.stdout}")
    assert "volunteer-turn.sh" in accounting[0]
    assert _settings(root)["hooks"]["UserPromptSubmit"][0]["hooks"][0][
        "command"] == read_hook, "and the registration itself is untouched"


def test_read_hook_registered_is_project_scoped_for_codex(root, home, monkeypatch):
    """The READ seam and the CAPTURE seam resolve DIFFERENT roots for Codex
    (#3818): capture lives in ``$CODEX_HOME``, while ``tortoise install codex``
    writes the read registration to ``<project>/.codex/hooks.json``. Reading the
    capture root here would answer False on every box and bring the false
    "not registered" sentence back in the other direction.

    Mutation: resolve the codex document through the capture layout root."""
    from tortoise.__main__ import read_hook_registered

    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    document = root / ".codex" / "hooks.json"
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{
        "hooks": [{"type": "command",
                   "command": "/opt/tortoise/tortoise/codex-hooks/volunteer-turn.sh codex"}]}]}}),
        encoding="utf-8")

    assert read_hook_registered("codex", root) is True


def test_read_hook_registered_refuses_to_guess_on_an_unreadable_document(root):
    """An unparsable document is ``None``, not ``False``: the caller must claim
    NOTHING rather than assert the hook is absent (the failure direction that
    would tell a user their injection was never installed).

    Mutation: return False on a parse error — this REDs."""
    from tortoise.__main__ import read_hook_registered

    path = root / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert read_hook_registered("claude", root) is None


#: The shapes `read_hook_registered` must answer without raising and without
#: over-claiming (#14935 review P2, second pass). The read runs AFTER a removal has
#: already landed, so an exception here is the worst outcome: the run reports
#: FAILED with exit 1 for a removal that succeeded, and the user reads a traceback
#: where their result should be. Verified against the recorder's own contract:
#: #3988 (non-UTF-8 settings) and #3999 (RecursionError from `json.loads`).
@pytest.mark.parametrize("payload, expected, why", [
    ({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "echo volunteer-turn.sh"}]}]}},
     False, "a mention is not a registration — the old substring test said True"),
    ({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command",
                    "command": "{live}/volunteer-turn.sh claude"}]}]}},
     False, "another product's LIVE script at a different path is not ours"),
    ({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command",
                    "command": "{dead}/volunteer-turn.sh claude"}]}]}},
     True, "a DEAD 2-token registration is a stale remnant of OUR install"),
    ({"hooks": []}, None,
     "a shape the installer REFUSES as uninterpretable is not 'nothing here'"),
    ({"other": 1}, False,
     "a document with no hooks object carries no registration"),
])
def test_read_hook_registered_answers_the_document_and_nothing_else(
        root, tmp_path, payload, expected, why):
    from tortoise.__main__ import read_hook_registered

    live_dir = tmp_path / "other-product"
    live_dir.mkdir()
    (live_dir / "volunteer-turn.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    decorated = json.loads(json.dumps(payload).replace(
        "{live}", str(live_dir)).replace("{dead}", str(tmp_path / "gone")))
    path = root / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(decorated), encoding="utf-8")

    assert read_hook_registered("claude", root) is expected, why


@pytest.mark.parametrize("raw", [
    b'{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",'
    b' "command": "echo \xff volunteer-turn.sh"}]}]}}',
    ("[" * 200000 + "]" * 200000).encode(),
], ids=["non-utf8", "recursion"])
def test_read_hook_registered_never_raises_on_an_unreadable_document(root, raw):
    """Neither a non-UTF-8 byte (#3988) nor a deeply nested document (#3999) may
    escape: `record off` has already printed its success lines by the time this
    read runs, so an exception turns a completed removal into exit 1."""
    from tortoise.__main__ import read_hook_registered

    path = root / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)

    assert read_hook_registered("claude", root) is None


def test_read_hook_registered_accepts_the_flat_entry_shape_it_owns(root):
    """`--uninstall`'s `_cmd_dict` reads a FLAT entry (the entry IS the command
    dict) as well as the nested matcher group, so this reader must too —
    otherwise a registration Tortoise provably wrote is reported as "nothing
    registered here", the false-absence direction of the same defect.

    Mutation: drop the flat-entry arm — this REDs."""
    from tortoise.__main__ import read_hook_registered

    path = root / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"command": "/gone/volunteer-turn.sh claude"}]}}), encoding="utf-8")

    assert read_hook_registered("claude", root) is True


def test_claude_off_claims_no_removal_it_did_not_perform_and_prescribes_nothing(
        cli, root):
    """Two claims the report must not make (#14935 review cycle 4, P2s).

    `record off` on a box whose hook scripts are already gone still subtracts the
    registrations, so `changed` is true while nothing was unlinked: the report's
    own first sentence says so, so this arm may not then say "only the recorder
    was removed". And it must NOT advise `tortoise install <harness>` — that
    command installs BOTH halves, so the advice would tell a user who just
    stopped recording to put the recorder back.

    Mutation: restore the unconditional clause, or the install advice — REDs."""
    assert install_capture("claude", root=root).ok
    for script in (root / ".claude" / "hooks").iterdir():
        script.unlink()

    result = cli("record", "off", "--harness", "claude")

    assert result.returncode == 0, result.stderr
    combined = result.stdout
    assert "no recorder files were present to remove" in combined, (
        "precondition: this run unlinked nothing")
    accounting = [ln for ln in combined.splitlines()
                  if "per-turn memory READ hook" in ln]
    assert accounting, combined
    assert "only the recorder was removed" not in accounting[0], (
        f"this run removed no recorder files — the clause contradicts its own "
        f"report; got: {accounting[0]}")
    assert "no recorder files were present either" in accounting[0]
    assert "tortoise install" not in accounting[0], (
        "`tortoise install <harness>` re-installs the capture seam this run just "
        f"removed — the advice has the wrong blast radius; got: {accounting[0]}")
