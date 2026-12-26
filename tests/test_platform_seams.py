"""Epic #2080 end-state platform seams — wave-1 verification (W3-style).

Covers the SHIPPED seam surfaces (issues #2123 Codex / #2126 Claude-family /
#2124 Cline + the shared per-turn reflex surface for the rest of #2119-#2126):

1. ``tortoise volunteer`` — the per-turn reflex CLI (raw-prompt stdin, JSON
   window, ``--json`` contract, clean-silence fail-open on an empty graph).
2. ``tortoise install`` — agent-first harness registration (codex /
   claude / cline) incl. merge-idempotency and uninstall.
3. ``tortoise/claude-hooks/volunteer-turn.sh`` — the SHIPPED UserPromptSubmit
   hook script, executed for real, asserting the per-harness OUTPUT
   contracts (codex/claude ``hookSpecificOutput.additionalContext``, cline
   ``contextModification`` as a FLAT STRING — Cline rejects any other shape)
   carry the reflex block; empty graph →
   empty stdout + exit 0 (content fail-open).

The reflex only surfaces EP-MEASURED points (neutral Beta(1,1) = 0.5 sits
below the 0.7 floor), so the seed wires evidence→claim IMPL + posterior
alphas directly — the documented seeding pattern shared with
test_selfhost_volunteer_context.py.

Self-contained embedded lane: clears TORTOISE_DB_URI and points
TORTOISE_DB_PATH at a per-test temp db (runs under any lane).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK = _REPO_ROOT / "tortoise" / "claude-hooks" / "volunteer-turn.sh"
_PY = sys.executable

_SEED = """
import os
from tortoise.sdk import TortoiseSDK
sdk = TortoiseSDK(db_path=os.environ["TORTOISE_DB_PATH"])
proj = sdk._get_proj()
# The private `def`s the class holds: #12901's FINAL batch privatised `create_point`
# and `create_operator` off the surface, so the retired public spellings raise here.
ev = sdk._create_point(
    "evidence",
    "CI deploys on main merge via GitHub Actions [supporting record]")
claim = sdk._create_point(
    "statement",
    "The CI pipeline deploys via GitHub Actions on main merge.")
sdk._create_operator("IMPL", ev["id"], [claim["id"]])
for pid, a, b in ((claim["id"], 12.0, 1.0), (ev["id"], 12.0, 1.0)):
    m = round(a / (a + b), 4)
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.confidence=$c, "
        "n.posterior_alpha=$a, n.posterior_beta=$b",
        params={"id": pid, "a": a, "b": b, "c": m})
sdk.close()
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Seed a measured embedded graph + hand back the child env dict.

    HOME is isolated to tmp_path so the file-config resolver
    (cwd/.tortoise, ~/.tortoise) can NEVER flip the child into hosted mode
    (a real hosted identity on the runner machine would make the
    local-graph tests vacuous/failing — see the wave-1 review P2).
    """
    db = tmp_path / "seams.db"
    base = {
        **os.environ,
        "TORTOISE_DB_PATH": str(db),
        "TORTOISE_DB_URI": "",
        "HOME": str(tmp_path / "home"),
    }
    subprocess.run(
        [_PY, "-c", _SEED], env=base, check=True,
        capture_output=True, timeout=120,
    )
    child_env = {
        **base, "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "_SEAM_CWD": str(tmp_path),
    }
    return child_env


def _isolated(tmp_path):
    """Env for empty/broken-db tests: isolated HOME, no db file."""
    return {
        **os.environ,
        "TORTOISE_DB_URI": "",
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "_SEAM_CWD": str(tmp_path),
    }


def _run(argv, env, stdin: str | None = None, cwd: str | None = None):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        input=stdin,
        env=env,
        cwd=cwd or env.get("_SEAM_CWD") or ".",
        capture_output=True,
        text=True,
        timeout=180,
    )


# ── 1. `tortoise volunteer` CLI ─────────────────────────────────────────


def test_volunteer_cli_raw_prompt_emits_block(env):
    """Hook ergonomics: a RAW prompt on stdin (no JSON envelope) surfaces a
    pointer block (the Claude/Codex UserPromptSubmit hook pipes raw text)."""
    r = _run(["volunteer"], env, stdin="How is CI deploy triggered?")
    assert r.returncode == 0, r.stderr
    assert "point/" in r.stdout  # a pointer id is emitted
    assert "CI pipeline deploys" in r.stdout


def test_volunteer_cli_json_window_and_contract(env):
    """JSON window input + --json returns the full contract shape."""
    window = json.dumps([{"role": "user", "content": "How is CI deploy triggered?"}])
    r = _run(["volunteer", "--json"], env, stdin=window)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["pointers"], "expected at least one pointer"
    assert data["block"]
    assert any(
        "CI pipeline" in ((p.get("synopsis") or "") + (p.get("label") or ""))
        for p in data["pointers"]
    )


def test_volunteer_cli_fail_open_on_empty_graph(tmp_path):
    """Empty graph → clean silence: empty stdout, exit 0 — never an error
    (a hook failure must not break the agent turn)."""
    env = _isolated(tmp_path)
    env["TORTOISE_DB_PATH"] = str(tmp_path / "empty.db")
    r = _run(["volunteer"], env, stdin="How is CI deploy triggered?")
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_volunteer_cli_unavailable_db_is_hard_error(tmp_path):
    """A genuinely broken db is a hard (non-zero) failure on stderr — the
    hook appends || true; honest errors are never masked as clean silence."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    env = _isolated(tmp_path)
    env["TORTOISE_DB_PATH"] = str(blocker / "g.db")
    r = _run(["volunteer"], env, stdin="anything")
    assert r.returncode != 0
    assert r.stderr


def test_volunteer_cli_json_error_contract(tmp_path):
    """--json failures emit {status: error, ...} on STDOUT (machine
    contract) instead of an empty stream."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    env = _isolated(tmp_path)
    env["TORTOISE_DB_PATH"] = str(blocker / "g.db")
    r = _run(["volunteer", "--json"], env, stdin="anything")
    assert r.returncode != 0
    data = json.loads(r.stdout)
    assert data["status"] == "error"


def test_volunteer_cli_raw_prompt_that_parses_as_json(tmp_path):
    """A raw prompt that happens to parse as JSON (scalar / foreign dict) is
    treated as a prompt, never a hard error (clean silence on an empty
    graph, exit 0)."""
    env = _isolated(tmp_path)
    env["TORTOISE_DB_PATH"] = str(tmp_path / "empty.db")
    for raw in ("123", "true", '{"prompt": "hello"}'):
        r = _run(["volunteer"], env, stdin=raw)
        assert r.returncode == 0, (raw, r.stderr)
        assert r.stdout.strip() == "", raw


#: A re-mention: a substantive STATEMENT that repeats the fact the previous
#: turn surfaced (never an explicit ask, which legitimately re-fires).
_RE_MENTION = "So CI deploys via GitHub Actions on main merge."


def test_volunteer_cli_prior_context_suppresses_a_re_mention(env):
    """#2120 scope "Cross-turn dedupe" — `--prior-context` is the input.

    The reflex's re-mention suppression reads ``prior_context`` and NOTHING
    else, so a per-turn seam that cannot pass it re-fires a pointer it already
    injected (the false fire the W3 harness scores as passing — it feeds
    prior_context through the SDK). Two invocations pin both polarities: the
    same window WITHOUT continuity re-fires, WITH the previously injected block
    it is suppressed.
    """
    first = _run(["volunteer", "--json"], env, stdin="How is CI deploy triggered?")
    assert first.returncode == 0, first.stderr
    block = json.loads(first.stdout)["block"]
    assert block.strip(), "the seeded claim must surface on the first turn"

    bare = _run(["volunteer", "--json"], env, stdin=_RE_MENTION)
    assert bare.returncode == 0, bare.stderr
    assert json.loads(bare.stdout)["pointers"], (
        "without continuity the pointer re-fires — this is the defect the "
        "--prior-context input exists to remove")

    with_prior = _run(
        ["volunteer", "--json", "--prior-context", block], env, stdin=_RE_MENTION)
    assert with_prior.returncode == 0, with_prior.stderr
    suppressed = json.loads(with_prior.stdout)
    # `degraded_reason is None` is load-bearing, not decoration: a
    # ``degraded_response`` is ALSO "no pointers, empty block" (fail-open), so
    # without it a regression that makes the --prior-context leg DEGRADE rather
    # than suppress reports as a PASS — the assertion would prove the shape of
    # the failure it exists to catch.
    assert suppressed.get("degraded_reason") is None, suppressed
    assert suppressed["pointers"] == [] and suppressed["block"] == "", (
        f"a pointer already surfaced in prior_context must not re-inject: {suppressed}")


def test_volunteer_cli_contract_dict_carries_prior_context(env):
    """The same continuity input through the JSON contract dict (the shape a
    plugin/hook pipes when it also wants the other knobs)."""
    first = _run(["volunteer", "--json"], env, stdin="How is CI deploy triggered?")
    block = json.loads(first.stdout)["block"]
    payload = json.dumps({
        "window": [{"role": "user", "content": _RE_MENTION}],
        "session_id": "sess-2120",
        "prior_context": block,
    })
    r = _run(["volunteer", "--json"], env, stdin=payload)
    assert r.returncode == 0, r.stderr
    contract = json.loads(r.stdout)
    assert contract.get("degraded_reason") is None, contract  # see the note above
    assert contract["pointers"] == [], r.stdout


# ── 2. `tortoise install` — agent-first harness registration ────────────


def test_install_codex_writes_registration(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "codex", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((tmp_path / ".codex" / "hooks.json").read_text())
    # Codex events are Vec<MatcherGroup> — each event entry wraps handlers in
    # a "hooks" array (flat {type, command} is silently ignored by codex).
    entry = cfg["hooks"]["UserPromptSubmit"][0]
    assert "hooks" in entry and "command" not in entry
    cmd = entry["hooks"][0]["command"]
    assert cmd.endswith("volunteer-turn.sh codex")
    assert Path(cmd.split()[0]).exists()  # the shipped hook is executable


def test_install_codex_idempotent_and_uninstall(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    _run(["install", "codex", "--dir", str(tmp_path)], env)
    _run(["install", "codex", "--dir", str(tmp_path)], env)
    cfg = json.loads((tmp_path / ".codex" / "hooks.json").read_text())
    assert len(cfg["hooks"]["UserPromptSubmit"]) == 1  # no duplicate
    r = _run(["install", "codex", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0
    cfg = json.loads((tmp_path / ".codex" / "hooks.json").read_text())
    assert "UserPromptSubmit" not in (cfg.get("hooks") or {})


def test_install_claude_merges_preserving_existing_hooks(tmp_path):
    existing = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "lint.sh"}]}
            ]
        },
        "enableAllProjectHooks": True,
    }
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(existing))
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "claude", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    cfg = json.loads(target.read_text())
    assert len(cfg["hooks"]["PreToolUse"]) == 1  # untouched
    # #3963: TWO of our per-turn registrations share the UserPromptSubmit event
    # — the read hook (volunteer-turn.sh) and the capture seam's spool hook
    # (session-turn.sh).  Each must land EXACTLY once; counting the matcher
    # GROUPS (`len(ups) == 1`) was only ever a proxy for that, and the proxy
    # is now wrong.  The read hook must still be the registration the read
    # half owns, and the foreign PreToolUse group above must survive.
    commands = [h.get("command", "")
                for e in cfg["hooks"]["UserPromptSubmit"]
                for h in e.get("hooks", [])]
    assert sum(c.endswith("volunteer-turn.sh claude") for c in commands) == 1, commands
    assert sum(c.endswith(".claude/hooks/session-turn.sh")
               for c in commands) == 1, commands


def test_install_claude_idempotent_reinstall(tmp_path):
    """Re-installing claude must NOT duplicate either UserPromptSubmit
    registration (regression: the merge dedup used to miss wrapper-shaped
    entries; #3963: the capture seam adds a SECOND, distinct hook on the same
    event, so the invariant is per-command, not per-group)."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    _run(["install", "claude", "--dir", str(tmp_path)], env)
    _run(["install", "claude", "--dir", str(tmp_path)], env)
    _run(["install", "claude", "--dir", str(tmp_path)], env)
    target = tmp_path / ".claude" / "settings.json"
    cfg = json.loads(target.read_text())
    commands = [h.get("command", "")
                for e in cfg["hooks"]["UserPromptSubmit"]
                for h in e.get("hooks", [])]
    assert sum(c.endswith("volunteer-turn.sh claude") for c in commands) == 1, commands
    assert sum(c.endswith(".claude/hooks/session-turn.sh")
               for c in commands) == 1, commands


def test_install_codex_refuses_non_object_config(tmp_path):
    """A config file whose top level is not a JSON object is refused with a
    clean error, never a traceback."""
    target = tmp_path / ".codex" / "hooks.json"
    target.parent.mkdir(parents=True)
    target.write_text("[1, 2, 3]")
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "codex", "--dir", str(tmp_path)], env)
    assert r.returncode == 1
    assert "not a JSON object" in r.stderr
    assert "Traceback" not in r.stderr


def test_install_cline_writes_hook_file(tmp_path):
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert hook.exists()
    assert os.access(hook, os.X_OK)  # Cline hooks are executed files
    assert "volunteer-turn.sh cline" in hook.read_text()
    # #2124: `.clinerules/hooks` is the ONE workspace hooks dir every Cline
    # surface reads (`apps/vscode/src/core/storage/disk.ts` ships
    # `hooksDir: ".clinerules/hooks"`). `.cline/hooks` is read by Cline's
    # SDK/CLI only, so writing there alone left the VS Code extension — the
    # surface a project install targets — with no hook at all.
    assert not (tmp_path / ".cline" / "hooks" / "UserPromptSubmit").exists()


def test_install_cline_refuses_overwrite_of_foreign_hook(tmp_path):
    """A pre-existing cline UserPromptSubmit hook that is NOT ours is
    refused (never overwritten)."""
    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/usr/bin/env bash\necho user-authored\n")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 1
    assert "refusing" in r.stderr.lower()
    assert "user-authored" in hook.read_text()  # untouched
    # --uninstall must refuse too (ownership check).
    r = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 1
    assert hook.exists()


def test_install_cline_uninstall_removes_own_hook(tmp_path):
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    _run(["install", "cline", "--dir", str(tmp_path)], env)
    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert hook.exists()
    r = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    assert not hook.exists()


def test_install_cline_migrates_the_legacy_registration(tmp_path):
    """#2124: an earlier release wrote `<dir>/.cline/hooks/UserPromptSubmit`,
    which Cline's VS Code extension never reads. Install must move to
    `.clinerules/hooks` AND remove OUR OWN legacy file, or the SDK/CLI (which
    reads both) would inject twice.

    MUTATION: drop the migration → a stale legacy file survives → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    legacy = tmp_path / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    os.chmod(legacy, 0o755)

    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit").exists()
    assert not legacy.exists(), "our own legacy registration was left behind"
    assert "legacy registration" in r.stdout


def test_install_cline_leaves_a_FOREIGN_legacy_hook_alone(tmp_path):
    """A user's own `.cline/hooks/UserPromptSubmit` is not ours to delete —
    ownership is the marker LINE (#2383), so migration must skip it and say so
    rather than fail the install.

    MUTATION: migrate without the ownership check → a user hook is destroyed
    → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    legacy = tmp_path / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    user_text = "#!/usr/bin/env bash\necho my own hook\n"
    legacy.write_text(user_text)

    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert legacy.exists() and legacy.read_text() == user_text
    assert "left untouched" in r.stderr


def test_install_cline_reports_a_failed_legacy_cleanup_as_a_note(tmp_path,
                                                               monkeypatch, capsys):
    """A best-effort cleanup must not turn a WORKING install into
    `Install failed:` (#2124 review P2).

    The live registration is written and reported installed FIRST; when the
    legacy file then cannot be unlinked (root-owned `.cline/hooks`, a read-only
    mount, root-squashed NFS) the run must say so and still exit 0. Aborting
    with `Install failed:` names nothing that was actually left behind, and is
    inconsistent with the migration's own ownership READ, which already treats
    an unreadable legacy file as merely reportable.

    MUTATION: drop the `except OSError` around the legacy unlink → the boundary
    turns PermissionError into `Install failed:` and exit 1 → RED.
    """
    import tortoise.__main__ as tmain

    root = tmp_path / "proj"
    legacy = root / ".cline" / "hooks" / "UserPromptSubmit"
    live = root / ".clinerules" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")

    real_unlink = Path.unlink

    def _refuse(path, *a, **kw):
        if path == legacy:
            raise PermissionError(13, "Permission denied", str(path))
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", _refuse)
    rc = tmain._install_read_hook_impl(_read_hook_args(root, harness="cline"))
    err = capsys.readouterr().err

    assert rc == 0, f"a working install was reported as a failure: {err}"
    assert "Install failed" not in err
    assert live.exists(), "the live registration must still be installed"
    assert "could not remove the legacy registration" in err
    assert legacy.exists(), "the unremovable path must be named, not dropped"


def test_install_cline_reports_a_failed_legacy_cleanup_on_uninstall_as_a_note(
        tmp_path, monkeypatch, capsys):
    """The uninstall half of the best-effort delete (#11588 review cycle 3).

    The install-side test covers the migration; this covers the uninstall loop,
    where the same `except OSError` exists for the same reason — and where its
    ABSENCE used to escape to the catch-all as
    `Install failed: PermissionError` (exit 1) after the other path had already
    been removed.

    The summary must key on OWNERSHIP, not on `removed`: with the only
    registration unremovable, `removed` is empty, and the old summary then said
    "No cline registration of ours … — nothing to remove" over our SURVIVING
    hook — the same false success in a different message.

    MUTATION: drop the `except OSError` → RED on `Install failed`; restore a
    `if not removed:` summary → RED on the "nothing to remove" assertion.
    """
    import tortoise.__main__ as tmain

    root = tmp_path / "proj"
    legacy = root / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")

    real_unlink = Path.unlink

    def _refuse(path, *a, **kw):
        if path == legacy:
            raise PermissionError(13, "Permission denied", str(path))
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", _refuse)
    rc = tmain._install_read_hook_impl(
        _read_hook_args(root, harness="cline", uninstall=True))
    out, err = capsys.readouterr()

    assert rc == 0, f"a best-effort cleanup was reported as a failure: {err}"
    assert "Install failed" not in err
    assert legacy.exists(), "the unremovable path must be named, not dropped"
    assert "could not remove" in err
    assert "nothing to remove" not in out, (
        "the summary claimed there was nothing of OURS to remove while our own "
        "hook survived the failed unlink")


def test_install_cline_does_not_retire_the_registration_it_just_wrote(tmp_path):
    """When `.cline` and `.clinerules` are the SAME path (a symlink either
    way — the natural way to give both Cline surfaces one hooks dir), the
    legacy migration must not run: it would delete the file this run wrote.

    Measured before the fix (#11588 review cycle 3), with `.cline ->
    .clinerules`: rc 0, `Installed …` AND `Removed the legacy registration …`,
    and `.clinerules/hooks/` EMPTY — a false PASS that left NO hook on any
    path, so the reflex silently never fired.

    MUTATION: drop the same-file guard → RED on `live.is_file()`.
    """
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".cline").symlink_to(".clinerules")
    live = root / ".clinerules" / "hooks" / "UserPromptSubmit"
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    r = _run(["install", "cline", "--dir", str(root)], env)
    assert r.returncode == 0, r.stderr
    assert live.is_file(), (
        "the registration was written and then retired through the symlink — "
        "no hook exists on any path")
    assert "Removed the legacy registration" not in r.stdout
    assert "SAME file" in r.stderr


def test_install_cline_refuses_a_FOREIGN_live_hook_at_the_live_target(
        tmp_path):
    """The LIVE target keeps STRICT identity (#11588 review cycle 3).

    The LEGACY path is judged by provenance (see its test); the live path must
    not be, or a user's own `.clinerules/hooks/UserPromptSubmit` invoking a
    DIFFERENT, still-existing `volunteer-turn.sh` would be overwritten on
    install and deleted on uninstall. Both sibling foreign-hook tests use text
    that fails the 2-token predicate under EITHER rule, so this is the only
    case that distinguishes them — and it pins the distinction.

    MUTATION: pass `relocated_ok=True` for every path → RED (install would
    succeed and clobber the user's file).
    """
    root = tmp_path / "proj"
    other = tmp_path / "other-install"
    other.mkdir()
    other_script = other / "volunteer-turn.sh"
    other_script.write_text(_HOOK.read_text())
    os.chmod(other_script, 0o755)
    user_text = ("#!/usr/bin/env bash\n"
                 f"exec {other_script} cline\n")
    live = root / ".clinerules" / "hooks" / "UserPromptSubmit"
    live.parent.mkdir(parents=True)
    live.write_text(user_text)
    os.chmod(live, 0o755)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    r = _run(["install", "cline", "--dir", str(root)], env)
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "already exists and is not our" in r.stderr
    assert live.read_text() == user_text, "the user's live hook was overwritten"

    u = _run(["install", "cline", "--dir", str(root), "--uninstall"], env)
    # rc 1: a refusal is still a refusal (#2383). What changed in cycle 9 is
    # that the refusal no longer SKIPS the cleanup — see the legacy test below.
    assert u.returncode == 1, (u.returncode, u.stdout, u.stderr)
    assert "refusing to delete it" in u.stderr
    assert live.read_text() == user_text, "the user's live hook was deleted"


def test_uninstall_cline_still_removes_our_legacy_hook_past_a_FOREIGN_live_one(
        tmp_path):
    """A foreign file at the LIVE target must not strand OUR legacy
    registration (#11588 review cycle 9).

    The live and legacy paths became different files in #2124, so a user's own
    `.clinerules/hooks/UserPromptSubmit` no longer implies ours at
    `.cline/hooks/UserPromptSubmit` is absent. Returning 1 on the foreign live
    hook skipped the uninstall loop entirely, leaving OUR file installed and
    still fired by Cline's SDK/CLI, while the message named only the live
    target — the R5 leak, in the one shape this change created.

    Also covers the same command when the live `target` sits behind an
    OUT-OF-ROOT `.clinerules` symlink holding a foreign hook: that path is only
    READ (never unlinked, ownership fails), so it must not block either.

    MUTATION: return 1 on a non-owned live target → RED on both rcs; guard the
    target on `exists()` alone → RED on the symlink case.
    """
    outside = tmp_path / "shared-clinerules"
    (outside / "hooks").mkdir(parents=True)
    foreign_outside = outside / "hooks" / "UserPromptSubmit"
    foreign_outside.write_text("#!/usr/bin/env bash\necho my own hook\n")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    # (a) an in-root foreign live target
    proj = tmp_path / "proj"
    (proj / ".clinerules" / "hooks").mkdir(parents=True)
    foreign_live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    foreign_live.write_text("#!/usr/bin/env bash\necho my own hook\n")
    legacy = proj / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 1, (u.returncode, u.stdout, u.stderr)
    assert not legacy.exists(), "OUR legacy registration was stranded"
    assert foreign_live.exists(), "a foreign live hook was deleted"
    assert "refusing to delete it" in u.stderr

    # (b) the same, with the live target behind an out-of-root symlink
    proj2 = tmp_path / "proj2"
    (proj2 / ".cline" / "hooks").mkdir(parents=True)
    legacy2 = proj2 / ".cline" / "hooks" / "UserPromptSubmit"
    legacy2.write_text("#!/usr/bin/env bash\n"
                       "exec /nonexistent/volunteer-turn.sh cline\n")
    (proj2 / ".clinerules").symlink_to(outside)

    u2 = _run(["install", "cline", "--dir", str(proj2), "--uninstall"], env)
    assert u2.returncode == 1, (u2.returncode, u2.stdout, u2.stderr)
    assert not legacy2.exists(), "OUR legacy registration was stranded"
    assert foreign_outside.exists(), "a FOREIGN file was deleted"



def test_install_cline_uninstall_removes_a_legacy_only_registration(tmp_path):
    """A user whose only registration is the legacy one can still uninstall —
    the `no registration → clean no-op` guard must not fire over a legacy
    file, or `--uninstall` becomes a silent leak.

    MUTATION: the pre-#2124 guard (`uninstall and not target.exists()`) →
    returns 0 without touching the legacy file → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    legacy = tmp_path / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")

    r = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    assert not legacy.exists(), "a legacy-only registration leaked"


# ── Devin CLI (#2124) — `.devin/hooks.v1.json`, the ONE JSON seam whose
#    file IS the hooks object (no `"hooks"` wrapper) ───────────────────────
# Contract verified against docs.devin.ai/cli/extensibility/hooks:
#   * the hooks object is the entire file (no wrapper key needed);
#   * the event → matcher-group shape ({"hooks": [{type, command}]}) is
#     identical to codex/claude — Devin's own PreToolUse example uses it;
#   * UserPromptSubmit stdin carries `prompt` and the output contract is
#     `hookSpecificOutput.additionalContext` (what volunteer-turn.sh emits
#     for the `devin` arg);
#   * `matcher` is tool-event-only — "use "" or omit" for UserPromptSubmit.


def test_install_devin_writes_unwrapped_registration(tmp_path):
    """`tortoise install devin` writes .devin/hooks.v1.json with the
    UserPromptSubmit key at the TOP LEVEL — a `"hooks"` wrapper is the codex/
    claude shape and would register nothing in Devin (it would read the file
    as an event named `hooks`)."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "devin", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    target = tmp_path / ".devin" / "hooks.v1.json"
    assert target.exists()
    cfg = json.loads(target.read_text())
    assert "hooks" not in cfg, f"devin's file must not be wrapped: {cfg}"
    cmd = cfg["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd.endswith("volunteer-turn.sh devin")
    assert Path(cmd.split()[0]).exists()  # the live shipped hook, quoted


def test_install_devin_preserves_other_events_and_foreign_hooks(tmp_path):
    """A pre-existing .devin/hooks.v1.json keeps every other event and the
    user's own UserPromptSubmit hook, on install AND on --uninstall."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    target.parent.mkdir(parents=True)
    cfg = {
        "PreToolUse": [{"matcher": "exec", "hooks": [
            {"type": "command", "command": "./guard.sh"}]}],
        "UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": "./user-hook.sh"}]}],
    }
    target.write_text(json.dumps(cfg))
    assert _run(["install", "devin", "--dir", str(tmp_path)],
                env).returncode == 0
    merged = json.loads(target.read_text())
    assert merged["PreToolUse"] == cfg["PreToolUse"]  # other event intact
    cmds = [h["command"] for e in merged["UserPromptSubmit"]
            for h in e["hooks"]]
    assert "./user-hook.sh" in cmds, "the user's own hook was destroyed"
    assert any(c.endswith("volunteer-turn.sh devin") for c in cmds)
    # Uninstall removes ONLY our entry — never the user's hook or other events.
    r = _run(["install", "devin", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    left = json.loads(target.read_text())
    assert left["PreToolUse"] == cfg["PreToolUse"]
    cmds = [h["command"] for e in left["UserPromptSubmit"]
            for h in e["hooks"]]
    assert cmds == ["./user-hook.sh"], cmds


def test_install_devin_idempotent_reinstall(tmp_path):
    """A second install is a byte-identical no-op (a re-run is the upgrade
    path) and never appends a duplicate registration."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    assert _run(["install", "devin", "--dir", str(tmp_path)],
                env).returncode == 0
    first = target.read_text()
    r = _run(["install", "devin", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert target.read_text() == first
    cfg = json.loads(first)
    assert len(cfg["UserPromptSubmit"]) == 1, cfg


def test_install_devin_uninstall_when_absent_is_clean_noop(tmp_path):
    """--uninstall with no registration is a clean no-op that creates NO
    file (the #2383 inversion) and does not traceback."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    r = _run(["install", "devin", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    assert "nothing to remove" in r.stdout
    assert "Traceback" not in r.stderr
    assert not target.exists()


def test_install_devin_refuses_malformed_config(tmp_path):
    """Invalid JSON, a non-object top level, and a non-list UserPromptSubmit
    are each REFUSED untouched — never clobbered, never a traceback."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    target.parent.mkdir(parents=True)
    for bad in ("{not json", "[1, 2]", '{"UserPromptSubmit": {"a": 1}}'):
        target.write_text(bad)
        r = _run(["install", "devin", "--dir", str(tmp_path)], env)
        assert r.returncode == 1, (bad, r.stdout)
        assert "Refusing" not in r.stdout
        assert target.read_text() == bad, f"config was clobbered: {bad}"
        assert "Traceback" not in r.stderr


def test_install_devin_rejects_non_devin_intent(tmp_path):
    """`install pi` (capture + per-turn read seam) must NOT fall into the devin
    target — and `install devin` must not touch a codex/claude/cline registration.

    HOME is isolated (#11584 review): `--dir` does NOT constrain a Pi install —
    the extension root is `~/.pi/agent/extensions` — so an inherited HOME made
    this row write the capture artifact, and (since the read seam landed) also
    opt the runner's own machine into per-turn prompt search, defeating the W4
    "installing the extension IS the opt-in" posture from a test invocation.
    Asserting the artifact landed under the isolated HOME is what makes the
    isolation load-bearing rather than cosmetic.
    """
    home = tmp_path / "home"
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    r = _run(["install", "pi", "--dir", str(tmp_path)], env)
    assert not (tmp_path / ".devin" / "hooks.v1.json").exists()
    assert r.returncode == 0  # pi installs its capture extension
    ext = home / ".pi" / "agent" / "extensions"
    assert (ext / "tortoise-capture.ts").is_file(), (
        "the install must write under the isolated HOME — an inherited HOME "
        f"writes into the operator's real ~/.pi instead (stdout: {r.stdout})"
    )
    # A devin install leaves a codex registration alone.
    env_codex = {**env, "CODEX_HOME": str(tmp_path / ".codex")}
    assert _run(["install", "codex", "--dir", str(tmp_path)],
                env_codex).returncode == 0
    codex_cfg = (tmp_path / ".codex" / "hooks.json").read_text()
    assert _run(["install", "devin", "--dir", str(tmp_path)],
                env_codex).returncode == 0
    assert (tmp_path / ".codex" / "hooks.json").read_text() == codex_cfg


def test_install_devin_refuses_symlink_escape(tmp_path):
    """A .devin/hooks.v1.json symlinked OUTSIDE the install root is refused —
    a repo symlink must not write through to a real user file."""
    outside = tmp_path / "outside" / "hooks.v1.json"
    outside.parent.mkdir(parents=True)
    outside.write_text('{"UserPromptSubmit": []}')
    proj = tmp_path / "proj"
    (proj / ".devin").mkdir(parents=True)
    (proj / ".devin" / "hooks.v1.json").symlink_to(outside)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "devin", "--dir", str(proj)], env)
    assert r.returncode == 1
    assert "Refusing" in r.stderr
    assert "volunteer-turn.sh" not in outside.read_text()  # untouched


def test_install_devin_warns_when_claude_hook_also_registered(tmp_path):
    """Devin reads `.claude/` hooks by default (read_config_from.claude), so a
    repo carrying BOTH registrations runs the reflex twice per turn. The
    install must SAY so (the duplicate is otherwise silent)."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    assert _run(["install", "claude", "--dir", str(tmp_path)],
                env).returncode == 0
    r = _run(["install", "devin", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert "read_config_from.claude" in r.stdout
    assert "twice" in r.stdout
    # No warning when nothing else registers the hook.
    clean = tmp_path / "clean"
    r = _run(["install", "devin", "--dir", str(clean)], env)
    assert "read_config_from.claude" not in r.stdout


def test_install_devin_advisory_never_fails_the_install(tmp_path):
    """The duplicate-injection note is ADVISORY: a .claude/settings.json it
    cannot parse (non-object JSON, a non-dict `hooks`, non-UTF-8 bytes) must
    leave the devin install a SUCCESS — never a reported FAILURE over a file
    the install already wrote."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    for bad in (b"[1, 2, 3]", b'{"hooks": "nope"}', b"\xff\xfe not utf-8"):
        settings.write_bytes(bad)
        if target.exists():
            target.unlink()
        r = _run(["install", "devin", "--dir", str(tmp_path)], env)
        assert r.returncode == 0, (bad, r.stderr)
        assert "FAILED" not in r.stderr and "Traceback" not in r.stderr
        assert target.exists(), bad
        assert "Installed" in r.stdout


def test_install_devin_repairs_stale_script_path(tmp_path):
    """Same stale-path repair as codex/claude — a dead volunteer-turn.sh
    path is rewritten in place, not left as a silent dead hook."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    target = tmp_path / ".devin" / "hooks.v1.json"
    target.parent.mkdir(parents=True)
    stale = "/old/vanished/path/volunteer-turn.sh devin"
    target.write_text(json.dumps({"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": stale}]}]}))
    r = _run(["install", "devin", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert "Repaired" in r.stdout
    cmd = json.loads(target.read_text())["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd != stale and cmd.endswith("volunteer-turn.sh devin")
    assert Path(cmd.split()[0]).exists()


def test_install_refuses_symlink_escape(tmp_path):
    """A .claude/settings.json symlinked OUTSIDE the install dir is refused
    — a repo symlink must not write through to a real user file."""
    outside = tmp_path / "outside" / "settings.json"
    outside.parent.mkdir(parents=True)
    outside.write_text('{"hooks": {}}')
    target_dir = tmp_path / "proj" / ".claude"
    target_dir.mkdir(parents=True)
    (target_dir / "settings.json").symlink_to(outside)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "claude", "--dir", str(target_dir.parent)], env)
    assert r.returncode == 1
    assert "Refusing" in r.stderr
    assert "volunteer-turn.sh" not in outside.read_text()  # untouched


def test_install_refuses_symlinked_intermediate_dir(tmp_path):
    """A symlinked INTERMEDIATE dir (.clinerules/ → outside) must refuse even when
    the leaf file does not exist yet — no write-through outside the root."""
    outside = tmp_path / "outside-hooks"
    outside.mkdir()
    proj = tmp_path / "proj"
    (proj / ".clinerules").parent.mkdir(parents=True, exist_ok=True)
    (proj / ".clinerules").symlink_to(outside)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 1
    assert "Refusing" in r.stderr
    assert not (outside / "hooks" / "UserPromptSubmit").exists()  # untouched


def test_uninstall_cline_ignores_an_outside_symlink_on_the_untouched_path(
        tmp_path):
    """The symlink-escape guard covers only paths the operation WRITES or
    DELETES (#11588 review cycle 5).

    With an in-root legacy registration and `.clinerules` symlinked to a dir
    OUTSIDE the root, an `--uninstall` used to refuse with
    "… resolves to … outside the install dir" and leave OUR OWN hook in place
    (measured: rc 1, hook still there; the base removed it, because the legacy
    path was not a candidate at all). Nothing was at risk: the file being
    deleted was in-root.

    The guard must still refuse the INSTALL in that same project — that one
    would write through the out-of-root symlink.

    MUTATION: guard every candidate unconditionally → RED on the uninstall rc.
    """
    outside = tmp_path / "shared-clinerules"
    outside.mkdir()
    proj = tmp_path / "proj"
    legacy = proj / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    (proj / ".clinerules").symlink_to(outside)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not legacy.exists(), (
        "an unrelated out-of-root symlink blocked the removal of OUR OWN "
        "in-root registration")

    # …while the write side of the SAME guard still holds.
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr
    assert not (outside / "hooks" / "UserPromptSubmit").exists()


def test_uninstall_cline_removes_the_live_hook_when_dot_cline_leaves_the_root(
        tmp_path):
    """Install, then the user symlinks `.cline` to a shared dir outside the
    root: `--uninstall` must still remove the LIVE registration it just
    installed (nothing of ours lives under the symlink), or the reflex keeps
    firing after the user asked to remove it (#11588 review cycle 5).

    MUTATION: guard every candidate unconditionally → RED (rc 1, hook kept).
    """
    outside = tmp_path / "shared-cline"
    outside.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, r.stderr
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert live.is_file()
    (proj / ".cline").symlink_to(outside)

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not live.exists(), (
        "the live registration survived an uninstall because of a symlink on "
        "the path it does not use")
def test_install_refuses_a_symlinked_LEGACY_path_before_deleting_through_it(
        tmp_path):
    """#2124: the escape guard must cover the LEGACY target too.

    The legacy registration is not merely READ during migration — it is
    UNLINKED, so a symlinked `<dir>/.cline` would send that delete OUTSIDE the
    install dir, exactly as a write would (and the old `.cline/hooks` path is
    precisely the one a user is most likely to have symlinked to a shared hooks
    directory).

    The file outside is OURS by the marker rule (a dead `exec` line, which
    `_cline_marker_owns` accepts), so the ownership check passes and the escape
    guard is the ONLY thing standing between the migration and a delete outside
    the root. That is what makes this the pin for the guard extension and not
    for the ownership check.

    MUTATION: drop `legacy_target` from the guard's candidate list
    (`for candidate in [target]:`) → the install proceeds and unlinks
    `outside/hooks/UserPromptSubmit` → RED. Before this test existed, all 27
    cline/symlink cases stayed GREEN under that mutation (measured).
    """
    outside = tmp_path / "outside-hooks"
    (outside / "hooks").mkdir(parents=True)
    victim = outside / "hooks" / "UserPromptSubmit"
    victim.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    proj = tmp_path / "proj"
    (proj / ".clinerules").parent.mkdir(parents=True, exist_ok=True)
    (proj / ".cline").symlink_to(outside)

    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(proj)], env)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "Refusing" in r.stderr
    assert victim.exists(), "the legacy DELETE reached outside the install dir"


def test_uninstall_refuses_a_symlinked_LEGACY_path_before_deleting_through_it(
        tmp_path):
    """The UNINSTALL half of the legacy-escape guard (#11588 review cycle 7).

    The install half is pinned above; the uninstall arm deletes the same
    out-of-root file and was unpinned — a mutant that drops `legacy_target`
    from the uninstall candidate list removed `outside/hooks/UserPromptSubmit`
    OUTSIDE the install root and exited 0, silently, with every existing test
    green (both other uninstall symlink tests point at an EMPTY outside dir, so
    the arm is skipped there).

    MUTATION: drop the existing-candidate scope on the uninstall arm → the
    outside file is deleted → RED.
    """
    outside = tmp_path / "outside-hooks"
    (outside / "hooks").mkdir(parents=True)
    victim = outside / "hooks" / "UserPromptSubmit"
    victim.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".cline").symlink_to(outside)

    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "Refusing" in r.stderr
    assert victim.exists(), "the uninstall DELETE reached outside the install dir"


def test_install_cline_survives_a_symlink_loop_at_the_legacy_path(tmp_path):
    """A loopy `<dir>/.cline` (the classic `ln -s .cline .cline` mistake) must
    not turn a COMPLETED install into a failure (#11588 review cycle 7).

    `_legacy_is_live_target()` compares `resolve()`d paths and is consulted
    AFTER the hook is written; `resolve()` raises RuntimeError — not OSError —
    on a loop, so the boundary reported
    `Install failed: RuntimeError: Symlink loop` with exit 1 while the 0755 hook
    sat on disk. That is the "working install reported as a failure" class
    R10 declares closed.

    MUTATION: let RuntimeError escape `_legacy_is_live_target` → RED on rc.
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".cline").symlink_to(".cline")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert "Install failed" not in r.stderr
    assert (proj / ".clinerules" / "hooks" / "UserPromptSubmit").is_file()


def test_install_cline_refuses_a_symlink_loop_at_the_primary_target(tmp_path):
    """A loop on `.clinerules` — or on `.clinerules/hooks` — is a clean
    REFUSAL, not `Install failed: RuntimeError: Symlink loop` (#11588 review
    cycle 9).

    `_escape_refusal()` calls `Path.resolve()` on every symlinked component
    between the root and the target, and `resolve()` raises RuntimeError — NOT
    OSError — on a loop. That exception escaped the guard, so an install into a
    project whose PRIMARY target was the loop died at the boundary with an
    internal type name and exit 1. Cycle 7 closed exactly this class for
    `.cline`, but that fix cannot reach here: `exists()` is False for a loop,
    so the legacy guard is never even called in this shape. An unresolvable
    path is not PROVEN to be inside the root, so it fails CLOSED.

    MUTATION: drop the `try/except` around `cp.resolve()` → RED on both
    params (`Install failed: RuntimeError: Symlink loop from '…'`).
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    for loopy, make in (
        ("clinerules", lambda proj: (proj / ".clinerules").symlink_to(
            ".clinerules")),
        ("hooks", lambda proj: (
            (proj / ".clinerules").mkdir(),
            (proj / ".clinerules" / "hooks").symlink_to("hooks"),
        )),
    ):
        proj = tmp_path / f"proj-{loopy}"
        proj.mkdir()
        make(proj)

        r = _run(["install", "cline", "--dir", str(proj)], env)

        assert r.returncode == 1, (loopy, r.returncode, r.stdout, r.stderr)
        assert "Refusing" in r.stderr, (loopy, r.stderr)
        assert "Symlink loop" not in r.stderr, (loopy, r.stderr)
        assert "Traceback" not in r.stderr, (loopy, r.stderr)
        # Nothing was written: the refusal happens before any write.
        assert not (proj / ".clinerules" / "hooks" / "UserPromptSubmit").is_file()


def test_uninstall_cline_ignores_a_FOREIGN_hook_behind_an_outside_symlink(
        tmp_path):
    """The legacy candidate is guarded only when the run would really DELETE
    it (#11588 review cycle 8).

    A FOREIGN `hooks/UserPromptSubmit` behind an out-of-root `.cline` is only
    ever READ — the migration and the uninstall both skip it — so letting it
    block refused an install that writes nothing there and an uninstall that
    left OUR in-root hook installed (measured: rc 1 both ways, with nothing
    outside the root at risk).

    MUTATION: guard the legacy path on `exists()` alone → RED on both rcs.

    ⛔ The out-of-root `.cline` must exist BEFORE the install, not after: it
    used to be created between the two arms, so the install arm asserted on a
    tree with NO legacy path at all and the refusal cycle 8 removed could have
    come back with this suite green (#11588 review cycle 9). Both arms now run
    against the same tree that actually holds the foreign registration.
    """
    outside = tmp_path / "shared-cline"
    (outside / "hooks").mkdir(parents=True)
    foreign = outside / "hooks" / "UserPromptSubmit"
    foreign.write_text("#!/usr/bin/env bash\necho my own hook\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".cline").symlink_to(outside)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    # Install writes only in-root: it must succeed and leave the foreign file be.
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert live.is_file()
    assert foreign.read_text() == "#!/usr/bin/env bash\necho my own hook\n"

    # Uninstall deletes only ours: it must succeed, and the foreign file stays.
    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not live.exists(), "our in-root hook survived an uninstall"
    assert foreign.exists(), "a FOREIGN file was deleted"


def test_uninstall_cline_removes_our_hook_despite_a_blocked_OTHER_candidate(
        tmp_path):
    """A refusal on ONE candidate must not strand our OTHER registration
    (#11588 review cycle 10).

    The pre-loop guards (a directory at the legacy path; our file behind an
    out-of-root symlink) returned 1 before the uninstall loop ran, so the
    registration that WAS removable stayed installed and still fired while the
    message named only the blocked path. R8 keeps the refusal; what it must not
    do is skip the rest of the work.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    # (a) a DIRECTORY sits at the legacy path; ours is at the live target.
    proj = tmp_path / "proj"
    (proj / ".cline" / "hooks" / "UserPromptSubmit").mkdir(parents=True)
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, (r.stdout, r.stderr)
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert live.is_file()
    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 1, (u.returncode, u.stdout, u.stderr)
    assert "is a directory" in u.stderr
    assert not live.exists(), "our live hook was stranded by a blocked legacy path"

    # (b) ours is at the legacy path; our live path sits behind an OUTSIDE
    #     symlink, so deleting through it would escape the root.
    outside = tmp_path / "shared"
    (outside / "hooks").mkdir(parents=True)
    our_outside = outside / "hooks" / "UserPromptSubmit"
    our_outside.write_text("#!/usr/bin/env bash\n"
                           "exec /nonexistent/volunteer-turn.sh cline\n")
    proj2 = tmp_path / "proj2"
    legacy = proj2 / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    (proj2 / ".clinerules").symlink_to(outside)
    u2 = _run(["install", "cline", "--dir", str(proj2), "--uninstall"], env)
    assert u2.returncode == 1, (u2.returncode, u2.stdout, u2.stderr)
    assert "Refusing" in u2.stderr
    assert not legacy.exists(), "our legacy hook was stranded by a blocked live path"
    assert our_outside.exists(), "the delete escaped the install root"


def test_uninstall_cline_dry_run_predicts_the_uninstall_not_a_write(tmp_path):
    """`--dry-run --uninstall` must model the UNINSTALL (#11588 review cycle 10).

    It used to print `[dry-run] would write <target>` — a write the operation
    never performs — and, after the legacy line moved into the install arm, it
    also promised a legacy removal that only an install does.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    proj = tmp_path / "proj"
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, r.stderr
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"

    d = _run(["install", "cline", "--dir", str(proj), "--uninstall",
              "--dry-run"], env)
    assert d.returncode == 0, (d.returncode, d.stdout, d.stderr)
    assert "would remove" in d.stdout
    assert "would write" not in d.stdout
    assert live.is_file(), "a dry run deleted the registration"

    # A refusal is predicted too: foreign live hook, nothing of ours.
    foreign = tmp_path / "foreign"
    (foreign / ".clinerules" / "hooks").mkdir(parents=True)
    (foreign / ".clinerules" / "hooks" / "UserPromptSubmit").write_text(
        "#!/usr/bin/env bash\necho mine\n")
    fd = _run(["install", "cline", "--dir", str(foreign), "--uninstall",
               "--dry-run"], env)
    fr = _run(["install", "cline", "--dir", str(foreign), "--uninstall"], env)
    assert fd.returncode == fr.returncode == 1, (fd.returncode, fr.returncode)
    assert "would write" not in fd.stdout


def test_uninstall_cline_removes_an_aliased_registration_once(tmp_path):
    """When `.cline` and `.clinerules` are ONE file, the uninstall must not
    schedule two removals of it (#11588 review cycle 11).

    Both paths got a `remove` verdict, so the second unlink failed with ENOENT
    and the run told the user to manually remove a file it had just removed —
    a success reported as a cleanup failure — while `--dry-run` predicted two
    removals that could not both happen.
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".cline").symlink_to(".clinerules")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, r.stderr
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    assert live.is_file()

    d = _run(["install", "cline", "--dir", str(proj), "--uninstall",
              "--dry-run"], env)
    assert d.returncode == 0, (d.returncode, d.stdout, d.stderr)
    assert d.stdout.count("would remove") == 1, d.stdout

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not live.exists()
    assert "could not remove" not in u.stderr, (
        "a successful uninstall reported a cleanup failure for a file it had "
        "just removed")
    assert u.stdout.count("Removed") == 1, u.stdout


def test_install_cline_dry_run_declares_the_legacy_unlink_it_will_perform(
        tmp_path):
    """The dry arm must predict the POST-write state (#11588 review cycle 11).

    With a leaf symlink at the live target pointing at the legacy file, the
    atomic write REPLACES the link, so afterwards the two paths are different
    files and the migration unlinks the legacy one. Evaluating the predicate
    before the write made `--dry-run` print only `would write` while the real
    run also performed an UNDECLARED delete.
    """
    proj = tmp_path / "proj"
    (proj / ".cline" / "hooks").mkdir(parents=True)
    legacy = proj / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    (proj / ".clinerules" / "hooks").mkdir(parents=True)
    (proj / ".clinerules" / "hooks" / "UserPromptSubmit").symlink_to(
        "../../.cline/hooks/UserPromptSubmit")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    d = _run(["install", "cline", "--dir", str(proj), "--dry-run"], env)
    assert d.returncode == 0, (d.returncode, d.stdout, d.stderr)
    assert "would remove the legacy registration" in d.stdout, d.stdout
    assert legacy.exists(), "the dry run deleted the legacy registration"

    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not legacy.exists(), "the real run did not perform the predicted unlink"
def test_uninstall_claude_does_not_refuse_a_settings_json_it_only_reads(
        tmp_path):
    """Guard a path iff the run WRITES or DELETES it (#11588 review cycle 11).

    A `settings.json` symlinked into a dotfiles repo is a path the run only
    READS when it holds nothing of ours, so #2383 promises the clean no-op
    (`nothing to remove`, rc 0). Pre-guarding `target` on every uninstall
    refused it with rc 1 and a message about a symlink the run never needed to
    touch — the over-block class the PR declares closed, on the shared JSON
    path.

    MUTATION: move the JSON-seam guard back above the ownership read → rc 1
    and a `Refusing:` line → RED.
    """
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    settings = dotfiles / "settings.json"
    settings.write_text('{"model": "x"}\n')
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "settings.json").symlink_to(settings)

    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "claude", "--dir", str(proj), "--uninstall"], env)

    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert "nothing to remove" in r.stdout + r.stderr, r.stdout + r.stderr
    assert "Refusing" not in r.stderr, r.stderr
    assert settings.read_text() == '{"model": "x"}\n'


def test_uninstall_claude_still_refuses_to_rewrite_through_an_escaping_symlink(
        tmp_path):
    """The other half of the same rule: moving the guard must not weaken it.

    A registration of OURS behind an out-of-root `settings.json` means the run
    really WOULD rewrite, so the guard still fires and nothing is touched
    (#11588 review cycles 11, 12).

    ⛔ The mechanism, stated correctly: `_atomic_write_text` writes a temp in
    `dst.parent` and `os.replace`s it onto `dst`, so for a LEAF symlink it
    REPLACES the link rather than writing through it — the dotfiles copy is
    safe even unguarded (the code's own note at `_install_read_hook_impl` says
    so). What the guard protects in THIS shape is the user's symlink: unguarded,
    the link is destroyed and a divergent in-root copy is planted. The shape
    where an unguarded write really lands OUTSIDE the root is a symlinked
    INTERMEDIATE DIRECTORY — pinned by the test below.

    MUTATION: delete the `_escape_refusal([target])` call at the write site →
    rc 0 and the symlink is replaced by a regular in-root file → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    donor = tmp_path / "donor"
    donor.mkdir()
    assert _run(["install", "claude", "--dir", str(donor)], env).returncode == 0
    shipped = (donor / ".claude" / "settings.json").read_text()

    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    settings = dotfiles / "settings.json"
    settings.write_text(shipped)
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    link = proj / ".claude" / "settings.json"
    link.symlink_to(settings)

    r = _run(["install", "claude", "--dir", str(proj), "--uninstall"], env)

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr, r.stderr
    assert link.is_symlink(), "the user's symlink was replaced by a local copy"
    assert settings.read_text() == shipped, (
        "the out-of-root settings.json was rewritten")


def test_uninstall_claude_refuses_to_write_through_a_symlinked_DIR_that_escapes(
        tmp_path):
    """A symlinked INTERMEDIATE directory is where an unguarded uninstall really
    writes OUTSIDE the root (#11588 review cycle 12).

    `_atomic_write_text` creates its temp in `dst.parent` and `os.replace`s it
    onto `dst`. When `.claude` itself is the symlink, `dst.parent` resolves
    outside the root, so the temp — and the replace — land there. That is a
    genuine out-of-root write, and the guard is the only thing that refuses it.

    MUTATION: delete the `_escape_refusal([target])` call at the write site →
    the outside `settings.json` is rewritten to the uninstalled document → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    donor = tmp_path / "donor"
    donor.mkdir()
    assert _run(["install", "claude", "--dir", str(donor)], env).returncode == 0
    shipped = (donor / ".claude" / "settings.json").read_text()

    outside = tmp_path / "dotfiles" / ".claude"
    outside.mkdir(parents=True)
    settings = outside / "settings.json"
    settings.write_text(shipped)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".claude").symlink_to(outside)

    r = _run(["install", "claude", "--dir", str(proj), "--uninstall"], env)

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr, r.stderr
    assert settings.read_text() == shipped, (
        "the out-of-root settings.json was rewritten through the dir symlink")


def test_uninstall_hermes_refuses_a_plugin_dir_that_escapes_the_root(tmp_path):
    """⛔ REGRESSION PIN for a deleted guard (#11588 review cycle 12).

    The escape guard's uninstall arm used to live in ONE shared pre-check,
    `if uninstall and harness != "cline" and _escape_refusal(...)`, which
    covered `hermes` as well as the JSON seams. Cycle 11 moved the guard to
    the JSON seams' write site and to the cline branch and left HERMES with
    none — so the branch that `unlink`s the bundled files, `rmtree`s
    `__pycache__` and `rmdir`s the plugin directory deleted a shared plugin
    OUTSIDE the install dir and exited 0 (measured). This pins the branch that
    was missed, not the rule that was followed.

    MUTATION: drop `if uninstall and _escape_refusal([target])` from the hermes
    branch → rc 0 and the out-of-root plugin files are DELETED → RED.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    donor = tmp_path / "donor"
    donor.mkdir()
    assert _run(["install", "hermes", "--dir", str(donor)], env).returncode == 0
    plugin = donor / ".hermes" / "plugins" / "tortoise-volunteer"
    assert plugin.is_dir(), "the donor install produced no plugin dir"

    outside = tmp_path / "shared" / ".hermes"
    (outside / "plugins").mkdir(parents=True)
    victim = outside / "plugins" / "tortoise-volunteer"
    shutil.copytree(plugin, victim)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".hermes").symlink_to(outside)

    r = _run(["install", "hermes", "--dir", str(proj), "--uninstall"], env)

    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr, r.stderr
    assert victim.is_dir(), "the out-of-root plugin was deleted"
    assert (victim / "plugin.yaml").is_file(), "files were deleted outside root"

    # The dry run must predict the same refusal, not a successful deletion.
    d = _run(["install", "hermes", "--dir", str(proj), "--uninstall",
              "--dry-run"], env)
    assert d.returncode == r.returncode, (d.returncode, d.stdout, d.stderr)
    assert "would uninstall" not in d.stdout, d.stdout


def test_uninstall_cline_removes_a_leaf_alias_on_BOTH_entries(tmp_path):
    """A symlink LEAF and the file it points at are two directory entries, so
    an uninstall must remove BOTH (#11588 review cycle 12, P1).

    De-duplicating by resolved path alone collapsed them, `unlink` removed only
    the link, and the run printed `Removed …` and exited 0 with our
    registration still live and still fired by Cline's SDK/CLI. `is_symlink()`
    is part of the identity for exactly this reason.
    """
    proj = tmp_path / "proj"
    (proj / ".cline" / "hooks").mkdir(parents=True)
    legacy = proj / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.write_text("#!/usr/bin/env bash\n"
                      "exec /nonexistent/volunteer-turn.sh cline\n")
    (proj / ".clinerules" / "hooks").mkdir(parents=True)
    (proj / ".clinerules" / "hooks" / "UserPromptSubmit").symlink_to(
        "../../.cline/hooks/UserPromptSubmit")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not legacy.exists(), (
        "the file behind the leaf symlink survived an uninstall that reported "
        "it had removed the registration")
    assert not (proj / ".clinerules" / "hooks" / "UserPromptSubmit").is_symlink()


def test_uninstall_cline_judges_an_aliased_registration_by_provenance(tmp_path):
    """Two path strings that are ONE file must not change the OWNERSHIP verdict
    (#11588 review cycle 12).

    With `.cline -> .clinerules`, the live path is the representative, and its
    STRICT identity rule declared a registration written by an older release
    (its script path still exists) foreign — `rc 1`, "nothing to remove", hook
    left live — while the SAME physical file at `.cline/hooks` without the
    alias is removed by the legacy path's provenance rule. Ownership is the OR
    of the rules across the collapsed entries.
    """
    old_install = tmp_path / "old-install"
    old_install.mkdir()
    old_script = old_install / "volunteer-turn.sh"
    old_script.write_text(_HOOK.read_text())
    os.chmod(old_script, 0o755)
    proj = tmp_path / "proj"
    (proj / ".clinerules" / "hooks").mkdir(parents=True)
    live = proj / ".clinerules" / "hooks" / "UserPromptSubmit"
    live.write_text(f"#!/usr/bin/env bash\nexec {old_script} cline\n")
    (proj / ".cline").symlink_to(".clinerules")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    u = _run(["install", "cline", "--dir", str(proj), "--uninstall"], env)
    assert u.returncode == 0, (u.returncode, u.stdout, u.stderr)
    assert not live.exists(), (
        "an aliased registration was declared foreign by the live path's strict "
        "rule and left installed")


def test_install_cline_retires_a_legacy_SYMLINK_into_the_live_path(tmp_path):
    """A legacy path that is itself a SYMLINK is its own directory entry, so
    retiring it removes only the link (#11588 review cycle 12).

    The same-file skip was written for the DIRECTORY alias (where unlinking the
    legacy path unlinks the registration); applied to a leaf symlink it left
    `.cline/hooks/UserPromptSubmit` live, pointing at the registration — so
    Cline's SDK/CLI still saw two hook paths — while the note claimed there was
    nothing to retire. Unlinking the link cannot touch the registration.
    """
    proj = tmp_path / "proj"
    (proj / ".cline" / "hooks").mkdir(parents=True)
    link = proj / ".cline" / "hooks" / "UserPromptSubmit"
    link.symlink_to("../../.clinerules/hooks/UserPromptSubmit")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    d = _run(["install", "cline", "--dir", str(proj), "--dry-run"], env)
    assert d.returncode == 0, (d.returncode, d.stdout, d.stderr)
    assert "would remove the legacy registration" in d.stdout, d.stdout
    assert link.is_symlink(), "the dry run removed the legacy link"

    r = _run(["install", "cline", "--dir", str(proj)], env)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not link.is_symlink() and not link.exists(), (
        "the legacy symlink survived, so the SDK/CLI still sees a second hook")
    assert (proj / ".clinerules" / "hooks" / "UserPromptSubmit").is_file()


def test_install_cline_refuses_directory_target(tmp_path):
    """A directory sitting at the cline hook path is a clean refusal, not a
    traceback."""
    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    hook.mkdir(parents=True)
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 1
    assert "is a directory" in r.stderr
    assert "Traceback" not in r.stderr


def test_install_cline_refuses_when_clinerules_is_a_rules_file(tmp_path):
    """`.clinerules` is ALSO Cline's rules-FILE convention, so a project can
    hold a regular file at that name — and then `.clinerules/hooks/` is
    unrepresentable.

    At the PR head the write died inside ``mkdir`` with
    ``NotADirectoryError: [Errno 20] Not a directory`` — an errno naming
    neither the cause nor the remedy — while ``--dry-run`` printed
    `[dry-run] would write …` and exited 0 for an install that cannot happen.
    So the assertion is the PAIR: both runs refuse, with the same actionable
    message, and the dry run promises nothing.
    """
    rules = tmp_path / ".clinerules"
    rules.write_text("Always use TypeScript.")
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    dry = _run(["install", "cline", "--dir", str(tmp_path), "--dry-run"], env)
    real = _run(["install", "cline", "--dir", str(tmp_path)], env)
    for r in (dry, real):
        assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
        assert "Install failed:" in r.stderr
        assert "not a directory" in r.stderr
        assert "Traceback" not in r.stderr
    assert "would write" not in dry.stdout
    # Nothing was created, and the user's rules file is untouched.
    assert rules.is_file()
    assert rules.read_text() == "Always use TypeScript."


def test_install_cline_refuses_a_dangling_clinerules_symlink(tmp_path):
    """An IN-ROOT DANGLING symlink at a directory the install must CREATE —
    either `.clinerules` or `.clinerules/hooks`: the symlink-escape guard lets
    it through (its target resolves inside the root), `exists()` reports it
    ABSENT, and `mkdir` still refuses to create a directory over the link.

    So an existence-only check was a FALSE PASS for this shape — `--dry-run`
    printed `would write` and exited 0 while the real run died on
    `FileExistsError` (measured, #11588 review cycles 2 and 4). ``is_symlink()``
    over BOTH components closes it, which is what makes R7's "prediction and
    real run agree" invariant true for every shape — and it was only true for
    `.clinerules` until the second component was added.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    for blocking in (".clinerules", ".clinerules/hooks"):
        root = tmp_path / blocking.replace("/", "-")
        (root / ".clinerules").mkdir(parents=True, exist_ok=True)
        link = root / blocking
        if blocking == ".clinerules":
            link.rmdir()
        link.symlink_to("nope")
        dry = _run(["install", "cline", "--dir", str(root), "--dry-run"], env)
        real = _run(["install", "cline", "--dir", str(root)], env)
        for r in (dry, real):
            assert r.returncode == 1, (blocking, r.returncode, r.stdout, r.stderr)
            assert "Install failed:" in r.stderr
            assert "not a directory" in r.stderr
            assert "Traceback" not in r.stderr
        assert "would write" not in dry.stdout, blocking


def test_install_cline_migrates_a_legacy_registration_whose_script_path_lives(
        tmp_path):
    """A pre-#2124 registration names the script path of the release that
    wrote it — and that path still EXISTS whenever the old install does (an
    upgrade that recreates the venv, a second checkout, a retained `uv tool`
    environment).

    The sibling tests all use `/nonexistent/volunteer-turn.sh` (a DEAD path),
    where identity and provenance agree. For a LIVE old path they disagree,
    and the strict rule reads OUR OWN file as foreign: install leaves BOTH
    hooks live — the SDK/CLI reads both dirs, so the reflex injects twice —
    and `--uninstall` exits 0 over a hook that still fires. The legacy path is
    judged by PROVENANCE for exactly this reason; the LIVE target keeps the
    strict rule, which `test_install_cline_refuses_overwrite_of_foreign_hook`
    pins.

    MUTATION: judge the legacy path by identity → RED on both assertions.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    old_install = tmp_path / "old-install"
    old_install.mkdir()
    old_script = old_install / "volunteer-turn.sh"
    old_script.write_text(_HOOK.read_text())
    os.chmod(old_script, 0o755)
    marker = f"#!/usr/bin/env bash\nexec {old_script} cline\n"
    legacy = tmp_path / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(marker)
    os.chmod(legacy, 0o755)

    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit").is_file()
    assert not legacy.exists(), (
        "our own legacy registration (its script path still on disk) was left "
        "live alongside the new one — the reflex would inject twice")

    # …and an uninstall must not report success over it either.
    legacy.write_text(marker)
    os.chmod(legacy, 0o755)
    u = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert u.returncode == 0, u.stderr
    assert not legacy.exists(), "uninstall leaked a live-path legacy marker"


def test_install_cline_ignores_a_directory_at_the_legacy_path(tmp_path):
    """A DIRECTORY at the LEGACY path is only reported by an install (which
    never unlinks it), so it must not refuse an install that does not touch
    it — before #2124 the legacy path was not an install input at all.

    MUTATION: guard `cline_paths` (target AND legacy) → RED: an otherwise
    perfect install refuses with "is a directory" (measured rc=1).
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    legacy = tmp_path / ".cline" / "hooks" / "UserPromptSubmit"
    legacy.mkdir(parents=True)

    r = _run(["install", "cline", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit").is_file()
    assert legacy.is_dir(), "a directory at the legacy path was not left alone"

    # …while an UNINSTALL still refuses: `.unlink()` on a directory raises.
    u = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert u.returncode == 1, (u.returncode, u.stdout, u.stderr)
    assert "is a directory" in u.stderr
    assert "Traceback" not in u.stderr


def test_volunteer_turn_hook_no_interpreter_fails_open(tmp_path):
    """No tortoise + no python3 resolvable → the hook exits 0 with empty
    output (fail-open preserved even when the reflex cannot run at all).
    PATH is kept to coreutils only (python3 lives in /usr/bin on macOS and
    cannot be split out of PATH); TORTOISE_SRC_DIR is redirected to an empty
    dir so the repo .venv fallbacks are never found."""
    coreutils = tmp_path / "coreutils"
    coreutils.mkdir()
    for tool, path in (("cat", "/bin/cat"), ("bash", "/bin/bash"),
                       ("tr", "/usr/bin/tr"), ("head", "/usr/bin/head"),
                       ("dirname", "/usr/bin/dirname")):
        (coreutils / tool).symlink_to(path)
    empty_src = tmp_path / "empty-src"
    empty_src.mkdir()
    env = {
        **os.environ,
        "PATH": str(coreutils),
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SRC_DIR": str(empty_src),
        "VIRTUAL_ENV": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_DB_PATH": str(tmp_path / "nope.db"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    r = _hook_run(env, "codex", json.dumps({"prompt": "hi"}), tmp_path)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


# ── 3. The SHIPPED volunteer-turn.sh per-harness output contracts ───────


def _hook_run(env, harness: str, stdin: str, tmp: Path):
    return subprocess.run(
        [_HOOK, harness],
        input=stdin,
        env=env,
        cwd=str(tmp),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _minimal_path(tmp_path) -> Path:
    """A PATH with ONLY the tools the hook uses (plus ``python3``) — no
    ``tortoise`` binary and no venv ``bin`` can leak in from the host."""
    utils = tmp_path / "utils"
    utils.mkdir()
    for tool, path in (("cat", "/bin/cat"), ("bash", "/bin/bash"),
                       ("tr", "/usr/bin/tr"), ("head", "/usr/bin/head"),
                       ("dirname", "/usr/bin/dirname"),
                       ("grep", "/usr/bin/grep"),
                       ("mkdir", "/bin/mkdir"), ("date", "/bin/date"),
                       ("mktemp", "/usr/bin/mktemp"), ("rm", "/bin/rm"),
                       ("python3", sys.executable)):
        (utils / tool).symlink_to(path)
    return utils


def test_volunteer_turn_hook_resolves_the_owning_venv_for_a_wheel_layout(
        tmp_path):
    """#2385 item 3: a WHEEL install puts the hook in
    ``<venv>/lib/python3.x/site-packages/tortoise/claude-hooks/``, so the
    source-checkout ``<module>/.venv/bin/tortoise`` probe can never match and
    the module fallback runs the AMBIENT ``python3`` — which does not have the
    wheel's dependencies — injecting nothing while reporting success. The hook
    must resolve the venv that OWNS the module dir (``pyvenv.cfg``) and run
    its console script.

    The fake package's ``__init__`` raises, so the ambient-interpreter module
    fallback can never accidentally succeed: only the owning venv's console
    script can produce the block."""
    venv = tmp_path / "venv"
    site = venv / "lib" / "python3.12" / "site-packages"
    hooks = site / "tortoise" / "claude-hooks"
    hooks.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    (site / "tortoise" / "__init__.py").write_text(
        "raise ImportError('wheel deps are not on the ambient interpreter')\n")
    hooked = hooks / "volunteer-turn.sh"
    hooked.write_text(_HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    hooked.chmod(0o755)
    (venv / "bin").mkdir()
    console = venv / "bin" / "tortoise"
    console.write_text(
        "#!/bin/bash\n"
        "cat > /dev/null\n"
        "printf '%s\\n' '- **Wheel reflex** → point/pt_wheel123 — owning "
        "venv'\n",
        encoding="utf-8")
    console.chmod(0o755)

    env = {
        **os.environ,
        "PATH": str(_minimal_path(tmp_path)),
        "HOME": str(tmp_path / "home"),
        "VIRTUAL_ENV": "",
        "TORTOISE_SRC_DIR": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_DB_PATH": str(tmp_path / "wheel.db"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    r = subprocess.run(
        [str(hooked), "codex"],
        input=json.dumps({"prompt": "what do we know about the wheel?"}),
        env=env, cwd=str(tmp_path), capture_output=True, text=True,
        timeout=180,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "pt_wheel123" in ctx, (
        f"the wheel hook must reach the OWNING venv's console script, got "
        f"{ctx!r} (stderr={r.stderr!r})")


def test_volunteer_turn_hook_codex_contract(env, tmp_path):
    """Codex/Claude UserPromptSubmit stdin JSON → hookSpecificOutput with
    additionalContext carrying the reflex block."""
    stdin = json.dumps(
        {"prompt": "How is CI deploy triggered?", "hook_event_name": "UserPromptSubmit"}
    )
    r = _hook_run(env, "codex", stdin, tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "point/" in ctx and "CI pipeline deploys" in ctx


def test_volunteer_turn_hook_cline_contract(env, tmp_path):
    """Cline `UserPromptSubmit` → `{"cancel": false, "contextModification": "…"}`.

    Both shapes here are Cline's OWN, re-derived from its source (#2124), not
    from our earlier guess — this test graded a fabricated contract until then:

    * stdin is NESTED: `hooks.proto` declares
      `UserPromptSubmitData user_prompt_submit = 12`, and `hook-factory.ts`
      serialises `jsonObj.userPromptSubmit` (defaulting `.prompt` to "").
    * stdout must carry `contextModification` as a **flat string**:
      `hooks.proto` `string context_modification = 1`, and
      `hook-factory.ts:74-84` returns
      "Invalid hook output: 'contextModification' must be a string" for
      anything else — so the `{"context": …}` object this arm used to emit
      reached no model on any Cline surface.

    MUTATION: emit the object shape → RED on the exact predicate Cline's
    validator applies. The INPUT half is NOT observable here — see
    ``test_volunteer_turn_hook_cline_stdin_prompt_is_extracted`` for why (the
    envelope CONTAINS the question, so retrieval still matches) and for the
    test that does discriminate it.
    """
    stdin = json.dumps({
        "userPromptSubmit": {
            "prompt": "How is CI deploy triggered?",
            "attachments": [],
        }
    })
    r = _hook_run(env, "cline", stdin, tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    # The predicate Cline's validator applies, verbatim.
    assert isinstance(out["contextModification"], str), (
        "Cline rejects a non-string contextModification — got "
        f"{type(out['contextModification']).__name__}: {out!r}")
    assert out.get("cancel") is False
    # The reflex must see the QUESTION, never the JSON envelope. Asserted on
    # WHAT IT RECEIVED, not on the reflex block: this test's reflex is the real
    # graph-seeded one, whose output never echoes the query — so an
    # "envelope not in the block" assertion here could never fire (measured:
    # reverting the nested read leaves this test GREEN). That discrimination
    # lives in test_volunteer_turn_hook_cline_stdin_prompt_is_extracted, where
    # the reflex is stubbed to echo its input.
    assert "point/" in out["contextModification"]
    assert "CI pipeline deploys" in out["contextModification"]


def test_volunteer_turn_hook_cline_stdin_prompt_is_extracted(tmp_path):
    """The reflex must be handed the QUESTION, not Cline's JSON envelope.

    Cline nests the prompt (`hooks.proto` declares
    `UserPromptSubmitData user_prompt_submit = 12`, and `hook-factory.ts`
    serialises `jsonObj.userPromptSubmit`), so a top-level-only extractor
    silently falls back to the whole stdin blob and queries the graph with
    JSON syntax instead of the user's question.

    The reflex is STUBBED here on purpose. The graph-seeded contract test
    CANNOT see this defect: the envelope CONTAINS the question text, so the
    retrieval leg still matches on the blob and the test stays green —
    measured, by reverting the nested read and re-running it. Only asserting
    what the reflex RECEIVED discriminates.

    MUTATION: drop the `userPromptSubmit` read → the echo carries the
    envelope → RED.
    """
    utils = _minimal_path(tmp_path)
    stub = tmp_path / "stubbin" / "tortoise"
    stub.parent.mkdir()
    # A Python stub so the hook's interpreter guard (`_tortoise_bin_qualifies`
    # reads the shebang) accepts it, exactly as it would a real console script.
    stub.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('REFLEX-PROMPT=[' + sys.stdin.read() + ']')\n")
    stub.chmod(0o755)

    question = "How is CI deploy triggered?"
    stdin = json.dumps({"userPromptSubmit": {"prompt": question,
                                             "attachments": []}})
    env = {
        **os.environ,
        "PATH": f"{stub.parent}:{utils}",
        "HOME": str(tmp_path / "home"),
        "VIRTUAL_ENV": "",
        "TORTOISE_DB_URI": "",
        "TORTOISE_DB_PATH": str(tmp_path / "nope.db"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    r = _hook_run(env, "cline", stdin, tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    # #16030 / #15819: `volunteer-turn.sh` passes the extracted prompt as a
    # JSON string (`json.dumps(prompt)`) so newlines/quotes/backslashes stay
    # intact on stdin while still stripping Cline's outer `userPromptSubmit`
    # envelope.
    raw_mod = out["contextModification"]
    assert raw_mod.startswith("REFLEX-PROMPT=[") and raw_mod.endswith("]"), raw_mod
    received_stdin = raw_mod[len("REFLEX-PROMPT=["):-1]
    assert json.loads(received_stdin) == question, (
        "the reflex did not receive the extracted user question — it was handed "
        f"{received_stdin!r}")


def test_volunteer_turn_hook_devin_contract(env, tmp_path):
    """Devin UserPromptSubmit (stdin carries `prompt`) →
    hookSpecificOutput.additionalContext, the contract docs.devin.ai
    documents for UserPromptSubmit injection."""
    stdin = json.dumps({
        "hook_event_name": "UserPromptSubmit",
        "prompt": "How is CI deploy triggered?",
        "session_id": "3f8d1c2a-0000-0000-0000-000000000000",
        "prompt_id": "b71e9d40-0000-0000-0000-000000000000",
    })
    r = _hook_run(env, "devin", stdin, tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "point/" in ctx and "CI pipeline deploys" in ctx


def test_volunteer_turn_hook_fail_open_empty_graph(tmp_path):
    """Empty graph → the hook emits NOTHING and exits 0 (content fail-open:
    the turn proceeds untouched when Tortoise has nothing to say)."""
    env = _isolated(tmp_path)
    env["TORTOISE_DB_PATH"] = str(tmp_path / "empty.db")
    r = _hook_run(env, "codex", json.dumps({"prompt": "hi there"}), tmp_path)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


# ── #2383 post-merge bug-hunt regressions ─────────────────────────────────
# (found by fresh-context reviewers on the merged wave-1 code)

def test_install_uninstall_when_absent_is_clean_noop(tmp_path):
    """--uninstall with NO registration must be a clean no-op — it must NOT
    invert into a fresh install (the pre-#2383 bug registered a per-turn
    hook on double-uninstall)."""
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    for harness, rel in (("codex", ".codex/hooks.json"),
                         ("claude", ".claude/settings.json"),
                         ("cline", ".clinerules/hooks/UserPromptSubmit")):
        target = tmp_path / rel
        r = _run(["install", harness, "--dir", str(tmp_path), "--uninstall"],
                 env)
        assert r.returncode == 0, (harness, r.stderr)
        assert "nothing to remove" in r.stdout, (harness, r.stdout)
        assert "Installed" not in r.stdout, harness  # the inversion bug
        assert not target.exists(), (harness, "no file may be created")
        # Double-uninstall after a real install also stays a clean no-op.
        _run(["install", harness, "--dir", str(tmp_path)], env)
        assert target.exists(), harness
        _run(["install", harness, "--dir", str(tmp_path), "--uninstall"], env)
        if harness == "cline":
            assert not target.exists(), harness  # cline unlinks its file
        else:
            cfg = json.loads(target.read_text())
            cmds = [h.get("command", "")
                    for e in (cfg.get("hooks") or {}).get("UserPromptSubmit", [])
                    for h in e.get("hooks", [])]
            if harness == "claude":
                # #3963: claude's capture seam registers its OWN per-turn hook
                # (session-turn.sh) on the same event, and `--uninstall` is
                # scoped to the read-hook registration — the command DISCLOSES
                # that the capture seam survives.  Requiring the event KEY to
                # be absent was only ever a proxy for "the read hook's
                # registration is gone"; assert the real thing instead.
                assert not any("volunteer-turn.sh" in c for c in cmds), cmds
                assert any(c.endswith(".claude/hooks/session-turn.sh")
                           for c in cmds), cmds
            else:
                assert "UserPromptSubmit" not in (cfg.get("hooks") or {}), harness
        r = _run(["install", harness, "--dir", str(tmp_path), "--uninstall"],
                 env)
        assert r.returncode == 0 and "nothing to remove" in r.stdout, harness
        if harness == "cline":
            assert not target.exists(), harness


def test_install_cline_uninstall_absent_no_traceback(tmp_path):
    """cline --uninstall with no hook file: clean message, no FileNotFound
    traceback (the pre-#2383 raw traceback path)."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    r = _run(["install", "cline", "--dir", str(tmp_path), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr
    assert "nothing to remove" in r.stdout


def test_install_codex_repairs_stale_script_path(tmp_path):
    """A registration pointing at a STALE (moved/dead) volunteer-turn.sh
    path is repaired in place on reinstall — not left as a silent dead hook
    while install reports success."""
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    stale = "/old/vanished/path/volunteer-turn.sh codex"
    cfg = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
                                                      "command": stale}]}]}}
    target = tmp_path / ".codex" / "hooks.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(cfg))
    r = _run(["install", "codex", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    assert "Repaired" in r.stdout
    cfg = json.loads(target.read_text())
    cmd = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd != stale
    assert cmd.endswith("volunteer-turn.sh codex")
    assert Path(cmd.split()[0]).exists()  # points at the live shipped hook


def test_install_claude_repairs_stale_script_path(tmp_path):
    """Same stale-path repair for the claude wrapper shape."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    stale = "/gone/volunteer-turn.sh claude"
    cfg = {"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": stale}]}]}}
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(cfg))
    r = _run(["install", "claude", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    cfg = json.loads(target.read_text())
    cmd = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd != stale and cmd.endswith("volunteer-turn.sh claude")


def test_install_uninstall_dangling_symlink_no_inversion(tmp_path):
    """R2 P1: --uninstall against a DANGLING in-root symlink target must be
    a clean no-op — the R1 guard's is_symlink() carve-out let it fall
    through to the fresh-install write (re-inverting the #2383 bug)."""
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    for harness, rel in (("codex", ".codex/hooks.json"),
                         ("claude", ".claude/settings.json")):
        target = tmp_path / rel
        target.parent.mkdir(parents=True)
        target.symlink_to(target.parent / "real-config" / "hooks.json")
        assert target.is_symlink() and not target.exists()  # dangling
        r = _run(["install", harness, "--dir", str(tmp_path), "--uninstall"],
                 env)
        assert r.returncode == 0, (harness, r.stderr)
        assert "nothing to remove" in r.stdout, (harness, r.stdout)
        assert "Installed" not in r.stdout, (harness, "inversion bug")
        dest = target.parent / "real-config" / "hooks.json"
        assert not dest.exists(), (harness, "no registration may be created")


def test_install_codex_leaves_user_wrapper_untouched(tmp_path):
    """R2 (security): an entry that WRAPS our script (firejail/venv-pinned)
    — merely CONTAINING the substring — must NEVER be rewritten on
    reinstall; the pre-R2 repair replaced the whole command and silently
    stripped the security wrapper."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    wrapped = ("'/usr/local/bin/firejail' "
               "'/opt/tortoise/volunteer-turn.sh' codex")
    cfg = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
                                                      "command": wrapped}]}]}}
    target = tmp_path / ".codex" / "hooks.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(cfg))
    r = _run(["install", "codex", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    cfg = json.loads(target.read_text())
    cmd = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd == wrapped  # untouched — wrapper preserved
    assert "Repaired" not in r.stdout
    assert len(cfg["hooks"]["UserPromptSubmit"]) == 1  # no duplicate


def test_install_codex_leaves_foreign_volunteer_hook_untouched(tmp_path):
    """R2 (security): another product's OWN live volunteer-turn.sh hook at a
    different path must not be hijacked by the repair."""
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    # A LIVE foreign volunteer engine hook at another path (still running) —
    # structurally identical to ours (2 tokens, harness word) but serving a
    # different engine: must not be hijacked by the repair.
    foreign_dir = tmp_path / "gbrain"
    foreign_dir.mkdir()
    (foreign_dir / "volunteer-turn.sh").write_text("#!/usr/bin/env bash\n")
    foreign = f"'{foreign_dir / 'volunteer-turn.sh'}' codex"
    cfg = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
                                                      "command": foreign}]}]}}
    target = tmp_path / ".codex" / "hooks.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(cfg))
    r = _run(["install", "codex", "--dir", str(tmp_path)], env)
    assert r.returncode == 0, r.stderr
    cfg = json.loads(target.read_text())
    cmd = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert cmd == foreign  # live foreign hook untouched
    assert len(cfg["hooks"]["UserPromptSubmit"]) == 1


def test_uninstall_never_deletes_config_the_installer_did_not_write(tmp_path):
    """#2383 (weak ownership markers): ``--uninstall`` must delete ONLY
    registrations this installer can PROVE it wrote.

    The old ownership marker was a substring (``"volunteer-turn.sh" in
    command``), so ``--uninstall`` silently DESTROYED config the install half
    explicitly refuses to rewrite (R2):

      * a user's WRAPPER of the script (firejail / venv-pinned),
      * another product's LIVE ``volunteer-turn.sh`` at a different path,
      * a cline hook that merely MENTIONS the script name in a comment.

    MUST NEVER HAPPEN: an uninstall never removes a registration it cannot
    prove it created.  The positive control (our own registration is still
    removed) is the other half of the pin — a refusal that also refuses our
    own hook would pass every survival assertion while breaking the command.
    """
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}

    # (a) codex: a user WRAPPER of our script survives --uninstall.
    wrap_dir = tmp_path / "wrap"
    wrapped = ("'/usr/local/bin/firejail' "
               "'/opt/tortoise/volunteer-turn.sh' codex")
    wrap_cfg = {"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": wrapped}]}]}}
    (wrap_dir / ".codex").mkdir(parents=True)
    (wrap_dir / ".codex" / "hooks.json").write_text(json.dumps(wrap_cfg))
    r = _run(["install", "codex", "--dir", str(wrap_dir), "--uninstall"],
             {**env, "HOME": str(wrap_dir), "CODEX_HOME": str(wrap_dir / ".codex")})
    assert "Traceback" not in r.stderr
    assert r.returncode == 1, r.stdout
    assert json.loads((wrap_dir / ".codex" / "hooks.json").read_text()) \
        == wrap_cfg, "a user wrapper was destroyed by --uninstall"

    # (b) codex: another product's LIVE hook at a different path survives.
    biz_dir = tmp_path / "foreign"
    foreign_dir = biz_dir / "gbrain"
    foreign_dir.mkdir(parents=True)
    foreign_script = foreign_dir / "volunteer-turn.sh"
    foreign_script.write_text("#!/usr/bin/env bash\n")
    foreign = f"'{foreign_script}' codex"
    foreign_cfg = {"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": foreign}]}]}}
    (biz_dir / ".codex").mkdir()
    (biz_dir / ".codex" / "hooks.json").write_text(json.dumps(foreign_cfg))
    r = _run(["install", "codex", "--dir", str(biz_dir), "--uninstall"],
             {**env, "HOME": str(biz_dir), "CODEX_HOME": str(biz_dir / ".codex")})
    assert "Traceback" not in r.stderr
    assert r.returncode == 1, r.stdout
    assert json.loads((biz_dir / ".codex" / "hooks.json").read_text()) \
        == foreign_cfg, "another product's live hook was destroyed"

    # (c) cline: a user hook that merely MENTIONS the script survives.
    men_dir = tmp_path / "mention"
    men_hook = men_dir / ".clinerules" / "hooks" / "UserPromptSubmit"
    men_hook.parent.mkdir(parents=True)
    user_text = ("#!/usr/bin/env bash\n"
                 "# I also have the tortoise volunteer-turn.sh installed\n"
                 'echo "my own logging hook"\n')
    men_hook.write_text(user_text)
    r = _run(["install", "cline", "--dir", str(men_dir), "--uninstall"], env)
    assert "Traceback" not in r.stderr
    assert r.returncode == 1, r.stdout
    assert men_hook.exists() and men_hook.read_text() == user_text, \
        "a user cline hook was destroyed by a mention of our script name"

    # (d) positive control — OUR OWN registrations are still removed.
    own_dir = tmp_path / "own"
    own_dir.mkdir(parents=True)
    own_env = {**env, "HOME": str(own_dir), "CODEX_HOME": str(own_dir / ".codex")}
    for harness in ("codex", "claude"):
        assert _run(["install", harness, "--dir", str(own_dir)],
                    own_env).returncode == 0
        r = _run(["install", harness, "--dir", str(own_dir), "--uninstall"],
                 own_env)
        assert r.returncode == 0, (harness, r.stderr)
    own_cfg = json.loads(
        (own_dir / ".codex" / "hooks.json").read_text())
    assert "UserPromptSubmit" not in (own_cfg.get("hooks") or {}), own_cfg
    # claude keeps the capture seam's own per-turn hook (#3963) — the read
    # half alone must be gone.
    cl_cfg = json.loads(
        (own_dir / ".claude" / "settings.json").read_text())
    cmds = [h.get("command", "")
            for e in cl_cfg.get("hooks", {}).get("UserPromptSubmit", [])
            for h in e.get("hooks", [])]
    assert not any("volunteer-turn.sh" in c for c in cmds), cmds
    own_cline = tmp_path / "own-cline"
    assert _run(["install", "cline", "--dir", str(own_cline)],
                env).returncode == 0
    r = _run(["install", "cline", "--dir", str(own_cline), "--uninstall"],
             env)
    assert r.returncode == 0, r.stderr
    assert not (own_cline / ".clinerules" / "hooks" / "UserPromptSubmit").exists()


# ── #3808 R27 — the read-half failure boundary is TOTAL, not a list ──────
# The boundary that turns a read-half failure into a populated "Install
# failed" refusal is a catch-all, not an exception enumeration.  The
# raise-set is NOT closed, and an `except (A, B, ...)` tuple is refutable by
# the next unenumerated member — which is exactly how #3987 ({"hooks": null}
# → TypeError) and #3988 (non-UTF-8 settings.json → UnicodeDecodeError)
# escaped the previous `(OSError, RuntimeError)`.  Each member below is raised
# deliberately and asserted to be a refusal (exit 1, populated stderr, no
# traceback) — a green suite that would also pass before the fix pins nothing.


def _install_env():
    return {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}


def _write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _loop_leaf(root: Path) -> None:
    """Two symlinks pointing at each other → ``Path.resolve()`` loops."""
    d = root / ".claude"
    d.mkdir(parents=True)
    (d / "a").symlink_to("b")
    (d / "b").symlink_to("a")
    (d / "settings.json").symlink_to("a")


_BOUNDARY_CASES = [
    # UnicodeDecodeError — a non-UTF-8 settings.json.  A ValueError, so the
    # old boundary let it escape as a traceback (#3988).  The assertion is the
    # OBSERVABLE contract (a populated refusal, no traceback), not the class
    # name: pinning "UnicodeDecodeError" would RED the day a local
    # UTF-8 guard emits its own message (#4001 R32).
    ("non-utf8-unicodedecodeerror", "claude",
     lambda r: _write_bytes(r / ".claude" / "settings.json",
                            b'{"hooks": {"note": "\xff\xfe"}}'),
     ["Install failed:"]),
    # RuntimeError — a symlink cycle, where Path.resolve() raises RuntimeError
    # (deliberately, not OSError) on CPython. Since #11588 review cycle 9 the
    # ESCAPE GUARD refuses it FIRST: a path whose destination cannot be
    # established is not PROVEN to be inside the root, so it fails CLOSED with
    # the guard's own `Refusing:` line instead of letting RuntimeError reach
    # the boundary and render as `Install failed: RuntimeError: Symlink loop`.
    # The observable contract is unchanged (exit 1, a populated refusal, no
    # traceback); the refusal is now EARLIER — it also fires in the write-free
    # dry run, so the capture half never writes — and it names the remedy.
    # The boundary's RuntimeError-family arm keeps its own coverage from
    # `deep-json-recursionerror` below.
    ("symlink-loop-refused-by-escape-guard", "claude", _loop_leaf,
     ["Refusing:", "symlink that cannot be resolved"]),
    # RecursionError (a RuntimeError subclass) — a deeply nested document.
    ("deep-json-recursionerror", "claude",
     lambda r: _write_bytes(r / ".claude" / "settings.json",
                            b"[" * 100_000 + b"]" * 100_000),
     ["Install failed:", "RecursionError"]),
    # IsADirectoryError — a directory where the registration file belongs.
    # #15816: Codex routes through capture_install's pre-flight refusal
    # ("exists but is not a regular file — refusing to touch it"), strictly
    # earlier than open() raising IsADirectoryError.
    ("directory-where-file-isadirectoryerror", "codex",
     lambda r: (r / ".codex" / "hooks.json").mkdir(parents=True),
     ["Install failed:", "not a regular file"]),
    # `.clinerules/hooks` as a regular FILE — the component the install has to
    # create. The read half refuses UP FRONT (#11588 review cycle 4): letting
    # ``mkdir`` raise meant ``--dry-run`` printed `would write` and exited 0
    # while the real run refused with FileExistsError.
    ("cline-hooks-as-file", "cline",
     lambda r: ((r / ".clinerules").mkdir(),
                (r / ".clinerules" / "hooks").write_text("x")),
     ["Install failed:", "not a directory"]),
    # `.clinerules` as a regular FILE — Cline's rules-FILE convention, so the
    # hooks DIRECTORY cannot be created there. The read half refuses UP FRONT
    # with the cause and the remedy (#11588 review) instead of letting
    # ``mkdir`` raise ``NotADirectoryError``, and before the ``--dry-run``
    # report, so the prediction never promises a write that cannot happen.
    ("cline-clinerules-as-rules-file", "cline",
     lambda r: (r / ".clinerules").write_text("x"),
     ["Install failed:", "not a directory"]),
]


@pytest.mark.parametrize(("case_id", "harness", "setup", "tokens"),
                         _BOUNDARY_CASES,
                         ids=[case[0] for case in _BOUNDARY_CASES])
def test_read_half_boundary_refuses_every_raise_set_member(
        tmp_path, case_id, harness, setup, tokens):
    """One mutation-verified check per declared member of the read half's
    raise-set: raise it deliberately; the boundary must hold — exit 1, a
    populated "Install failed" line, and NO traceback."""
    setup(tmp_path)
    env = {**_install_env(), "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex")}
    r = _run(["install", harness, "--dir", str(tmp_path)], env)
    assert r.returncode == 1, (case_id, r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, (case_id, r.stderr)
    for token in tokens:
        assert token in r.stderr, (case_id, token, r.stderr)


def test_read_half_wrong_shape_hooks_null_is_never_a_traceback(tmp_path):
    """A valid-JSON ``{"hooks": null}`` must reach a DEFINED state — a clean
    populated refusal OR a clean install — never an uncaught traceback.

    This asserts the OBSERVABLE contract, not the internal exception class
    (#4001 R32).  It was previously a ``_BOUNDARY_CASES`` entry asserting
    ``"Install failed:"`` + ``TypeError``.  But the ``TypeError`` is the
    DEFECT, not the contract: #3987's own stated fix
    (``existing_json["hooks"] = hooks`` — write the normalized hooks back)
    makes the read half install over ``{"hooks": null}``, exactly as
    ``tortoise hooks upgrade`` already does, so there is no refusal and no
    ``TypeError`` to name — and the old guard turned RED under that fix, i.e.
    it pinned the defect (a correct fix breaks the test written to protect
    it).  Both outcomes below satisfy the boundary's real contract; a
    traceback never does.

    Mutation: revert the read-half boundary to the old
    ``(OSError, RuntimeError)`` tuple — the ``TypeError`` escapes as a
    traceback and ``"Traceback" not in r.stderr`` REDs."""
    _write_bytes(tmp_path / ".claude" / "settings.json", b'{"hooks": null}')
    r = _run(["install", "claude", "--dir", str(tmp_path)], _install_env())
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode in (0, 1), (r.returncode, r.stdout, r.stderr)
    if r.returncode == 1:
        assert "Install failed:" in r.stderr, r.stderr


def test_read_half_boundary_permission_error(tmp_path):
    """PermissionError — an unreadable settings.json is a refusal, not a
    traceback.  Skipped as root (mode bits are not enforced)."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores file mode bits")
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text('{"hooks": {}}')
    target.chmod(0o000)
    try:
        r = _run(["install", "claude", "--dir", str(tmp_path)],
                 _install_env())
    finally:
        target.chmod(0o600)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "Install failed:" in r.stderr, r.stderr
    assert "PermissionError" in r.stderr, r.stderr


def test_read_half_boundary_top_level_null_is_clean_refusal(tmp_path):
    """`null` at the top level is the locally-handled member of the
    raise-set: the shape guard's populated refusal, never the boundary's
    generic message and never a traceback."""
    (tmp_path / ".claude").mkdir(parents=True)
    (tmp_path / ".claude" / "settings.json").write_text("null")
    r = _run(["install", "claude", "--dir", str(tmp_path)], _install_env())
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert "not a JSON object" in r.stderr, r.stderr


def test_read_half_boundary_catches_unenumerated_exception(
        monkeypatch, capsys):
    """The property that makes this a CLASS fix: an exception member no
    hand-written list would carry is STILL a refusal.  This is the mutation
    the old `(OSError, RuntimeError)` tuple failed."""
    import tortoise.__main__ as tmain

    class _NotInAnyList(Exception):
        pass

    def _boom(_args):
        raise _NotInAnyList("a member a hand-written list would miss")

    monkeypatch.setattr(tmain, "_install_read_hook_impl", _boom)
    rc = tmain._install_read_hook(argparse.Namespace())
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "Install failed: _NotInAnyList:" in err, err
    assert "Traceback" not in err, err


def test_read_half_boundary_reraises_memory_error(monkeypatch):
    """MemoryError is the one raise-set member a refusal is the wrong answer
    for (the refusal message itself allocates) — it must PROPAGATE, so the
    boundary is not silently swallowing resource exhaustion."""
    import tortoise.__main__ as tmain

    def _oom(_args):
        raise MemoryError("pretend the process cannot allocate")

    monkeypatch.setattr(tmain, "_install_read_hook_impl", _oom)
    with pytest.raises(MemoryError):
        tmain._install_read_hook(argparse.Namespace())


# ── #3918 — the read-hook writes are DURABLE, not just conditional ──────
# #3808 made the read half's write CONDITIONAL (a byte-identical document is
# not rewritten), but the write itself was still a plain ``Path.write_text``:
# truncate-in-place, so a crash / ENOSPC / kill between the truncate and the
# last byte left the user's own ``settings.json`` — the file holding THEIR
# hook registrations and unrelated settings — truncated or invalid JSON.  Each
# test below fails on the pre-#3918 code (``write_text``) and passes on the
# atomic one, so they pin the DURABILITY property rather than the refactor.

_FOREIGN_DOC = {
    "hooks": {
        "PreToolUse": [
            {"matcher": "Edit|Write",
             "hooks": [{"type": "command", "command": "lint.sh"}]}
        ]
    },
    "enableAllProjectHooks": True,
}


def _read_hook_args(root: Path, harness: str = "claude", **overrides):
    """The minimal Namespace ``_install_read_hook_impl`` reads."""
    fields = {"harness": harness, "dir": str(root), "dry_run": False,
              "uninstall": False, "list": False}
    fields.update(overrides)
    return argparse.Namespace(**fields)


def _no_space_left(_src, _dst, *_a, **_k):
    """The last syscall of an atomic write failing — ENOSPC on the rename."""
    raise OSError(28, "No space left on device")


def _assert_no_temp_leftovers(directory: Path, stem: str) -> None:
    stray = sorted(p.name for p in directory.glob(f"{stem}.*.tortoise-tmp"))
    assert not stray, f"stray temp file(s) left behind: {stray}"


def test_read_hook_merge_swaps_the_directory_entry(tmp_path):
    """The merge REPLACES the document; it never rewrites the live inode.

    The inode assertion is the atomicity property itself: ``write_text``
    truncates the file it already has, so the inode it reports is the one a
    reader saw (and, mid-crash, a half-written one).  ``os.replace`` frees the
    old inode only after the new one is linked, so the two can never collide.

    MUTATION: swap ``_atomic_write_text`` back for ``target.write_text(out)``
    → same inode → RED.
    """
    import tortoise.__main__ as tmain

    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(_FOREIGN_DOC))
    os.chmod(target, 0o640)  # a shared settings.json must keep its mode
    before_inode = target.stat().st_ino

    assert tmain._install_read_hook_impl(_read_hook_args(tmp_path)) == 0

    assert target.stat().st_ino != before_inode, (
        "the destination inode was reused — the document was rewritten in "
        "place, so a crash mid-write can still truncate it")
    assert (target.stat().st_mode & 0o777) == 0o640, "mode was narrowed"
    cfg = json.loads(target.read_text(encoding="utf-8"))
    assert cfg["enableAllProjectHooks"] is True, "foreign setting lost"
    assert len(cfg["hooks"]["PreToolUse"]) == 1, "foreign hook lost"
    commands = [h.get("command", "")
                for e in cfg["hooks"]["UserPromptSubmit"]
                for h in e.get("hooks", [])]
    assert any(c.endswith("volunteer-turn.sh claude") for c in commands)
    _assert_no_temp_leftovers(target.parent, "settings.json")


def test_read_hook_merge_failure_leaves_the_document_intact(
        tmp_path, monkeypatch, capsys):
    """A failed write leaves the user's file BYTE-IDENTICAL.

    The failure is injected at the rename — the one syscall every atomic
    write ends on — so the assertion covers the whole window a truncating
    write would have exposed.

    MUTATION: ``write_text`` → the new document is already on disk when the
    injected failure would have fired, rc is 0, and the bytes changed → RED.
    """
    import tortoise.__main__ as tmain

    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(_FOREIGN_DOC))
    before = target.read_bytes()
    before_inode = target.stat().st_ino

    monkeypatch.setattr(os, "replace", _no_space_left)
    rc = tmain._install_read_hook(_read_hook_args(tmp_path))
    err = capsys.readouterr().err

    assert rc == 1, "a failed write must not report success"
    assert "Traceback" not in err, err
    assert "Install failed: OSError" in err, err
    assert target.read_bytes() == before, "the document was damaged"
    assert target.stat().st_ino == before_inode
    _assert_no_temp_leftovers(target.parent, "settings.json")


def test_read_hook_uninstall_write_back_is_atomic(
        tmp_path, monkeypatch, capsys):
    """``--uninstall``'s write-back is the same write, so it is the same fix.

    MUTATION: ``write_text`` → the uninstall lands (rc 0, registration gone)
    even though the rename failed → RED.
    """
    import tortoise.__main__ as tmain

    target = tmp_path / ".claude" / "settings.json"
    assert tmain._install_read_hook_impl(_read_hook_args(tmp_path)) == 0
    registered = target.read_bytes()
    assert b"volunteer-turn.sh" in registered
    before_inode = target.stat().st_ino

    monkeypatch.setattr(os, "replace", _no_space_left)
    rc = tmain._install_read_hook(
        _read_hook_args(tmp_path, uninstall=True))
    err = capsys.readouterr().err

    assert rc == 1, "an uninstall that could not be written reported success"
    assert "Traceback" not in err, err
    assert target.read_bytes() == registered, (
        "the registration survived the failed write-back")
    assert target.stat().st_ino == before_inode
    _assert_no_temp_leftovers(target.parent, "settings.json")


def test_read_hook_merge_does_not_write_through_a_hardlink(tmp_path):
    """A hard-linked ``settings.json`` is REPLACED, not written through.

    ``write_text`` opens the existing inode, so every other link to it (a
    dotfile-manager copy, a second checkout, a backup hardlink) silently
    receives our registration too.  ``rename(2)`` swaps the NAME, so the
    sibling link keeps the bytes the user put there.

    MUTATION: ``write_text`` → ``linked.json`` gains volunteer-turn.sh → RED.
    """
    import tortoise.__main__ as tmain

    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    payload = json.dumps(_FOREIGN_DOC)
    target.write_text(payload)
    sibling = tmp_path / "settings-linked-elsewhere.json"
    os.link(target, sibling)

    assert tmain._install_read_hook_impl(_read_hook_args(tmp_path)) == 0

    assert "volunteer-turn.sh" in target.read_text(encoding="utf-8")
    assert sibling.read_text(encoding="utf-8") == payload, (
        "the write went THROUGH the hardlink into a file we do not own")
    assert sibling.stat().st_ino != target.stat().st_ino, "link not broken"


def test_cline_marker_failure_leaves_the_marker_and_its_mode(tmp_path,
                                                            monkeypatch,
                                                            capsys):
    """The cline arm's write is durable too — and it carries the exec bit.

    MUTATION: the pre-#3918 ``write_text`` + post-hoc ``chmod`` → the dead
    path is already replaced when the rename fails → RED; and a post-replace
    ``chmod`` loses the mode on the failure path.
    """
    import tortoise.__main__ as tmain

    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    hook.parent.mkdir(parents=True)
    # A DEAD two-token marker — structurally ours, so the installer proceeds
    # to the repair write instead of refusing a foreign hook.
    hook.write_text("#!/usr/bin/env bash\n"
                    "exec /nonexistent/volunteer-turn.sh cline\n")
    os.chmod(hook, 0o755)
    before = hook.read_bytes()
    before_inode = hook.stat().st_ino

    monkeypatch.setattr(os, "replace", _no_space_left)
    rc = tmain._install_read_hook(
        _read_hook_args(tmp_path, harness="cline"))
    err = capsys.readouterr().err

    assert rc == 1, "a failed write must not report success"
    assert "Traceback" not in err, err
    assert hook.read_bytes() == before, "the marker was damaged"
    assert hook.stat().st_ino == before_inode
    assert (hook.stat().st_mode & 0o111) == 0o111, "exec bit lost"
    _assert_no_temp_leftovers(hook.parent, "UserPromptSubmit")


def test_cline_marker_is_installed_atomically_with_its_exec_bit(tmp_path):
    """The success path: fresh inode, mode 0o755, no temp left.

    MUTATION: ``write_text`` → same inode → RED.
    """
    import tortoise.__main__ as tmain

    hook = tmp_path / ".clinerules" / "hooks" / "UserPromptSubmit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/usr/bin/env bash\n"
                    "exec /nonexistent/volunteer-turn.sh cline\n")
    before_inode = hook.stat().st_ino

    assert tmain._install_read_hook_impl(
        _read_hook_args(tmp_path, harness="cline")) == 0

    assert hook.stat().st_ino != before_inode
    assert (hook.stat().st_mode & 0o777) == 0o755
    assert "volunteer-turn.sh cline" in hook.read_text(encoding="utf-8")
    assert "/nonexistent" not in hook.read_text(encoding="utf-8")
    _assert_no_temp_leftovers(hook.parent, "UserPromptSubmit")


def test_fresh_registration_is_written_atomically(tmp_path, monkeypatch,
                                                  capsys):
    """The fresh-file branch (no existing document) is the same write.

    A failed write must leave NO registration behind: a half-written
    ``hooks.json`` that no longer parses is worse than a non-zero exit.

    MUTATION: ``write_text`` → the document exists after the failed run → RED.
    """
    import tortoise.__main__ as tmain

    target = tmp_path / ".codex" / "hooks.json"

    monkeypatch.setattr(os, "replace", _no_space_left)
    rc = tmain._install_read_hook(_read_hook_args(tmp_path, harness="codex"))
    err = capsys.readouterr().err

    assert rc == 1, "a failed write must not report success"
    assert "Traceback" not in err, err
    assert not target.exists(), "a failed install left a registration behind"
    _assert_no_temp_leftovers(target.parent, "hooks.json")

    # Success path: a fresh file lands 0o644 — the policy the capture half
    # applies to the same settings.json — never mkstemp's 0600.
    monkeypatch.undo()
    assert tmain._install_read_hook_impl(
        _read_hook_args(tmp_path, harness="codex")) == 0

    assert (target.stat().st_mode & 0o777) == 0o644
    cfg = json.loads(target.read_text(encoding="utf-8"))
    assert "UserPromptSubmit" in cfg["hooks"]
    _assert_no_temp_leftovers(target.parent, "hooks.json")


# ── #2369 per-turn reflex trust boundary (co-sourced identity) ──────────
# (trust-posture hardening: file-sourced keys never take their destination
# from env; a repo .tortoise can never supply a transmitting identity; a
# hosted-against-file run prints a stderr endpoint-mode note.)


class _RecordingStub(BaseHTTPRequestHandler):
    """Localhost HTTP stub that records (path, Authorization) per hit and
    answers JSON. Subclass per test to set `body` + a fresh `hits` list.

    Hosted reflex runs POST /v1/context and print the returned "block";
    hosted team commands GET /v1/team. The child subprocess connects to
    the loopback port the test serves on — hermetic, no real network.
    """
    body: ClassVar[dict] = {"block": "stub"}
    hits: ClassVar[list] = []

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        self.hits.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "body_len": length,
            "body": body,
        })
        payload = json.dumps(self.body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self._answer()

    def do_GET(self):
        self._answer()

    def log_message(self, *_args):
        pass


@contextlib.contextmanager
def _stub_server(handler):
    """Serve `handler` on an ephemeral loopback port until the context ends."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _write_global_credentials(home: Path, api_key: str, api_url: str) -> Path:
    """Write the user-global ~/.tortoise/credentials.json (signup shape)."""
    d = home / ".tortoise"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "credentials.json"
    f.write_text(json.dumps({"api_key": api_key, "api_url": api_url}))
    f.chmod(0o600)
    return f


def _trust_env(tmp_path: Path, home: Path | None = None) -> dict:
    """Isolated-HOME child env for trust tests: no real identity leaks in,
    no docker lane, empty api-key vars for the test to poison deliberately."""
    env = {
        **os.environ,
        "TORTOISE_DB_URI": "",
        "HOME": str(home or (tmp_path / "home")),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "_SEAM_CWD": str(tmp_path),
    }
    env.pop("TORTOISE_API_KEY", None)
    env.pop("TORTOISE_API_URL", None)
    return env


class TestVolunteerTrustBoundary:
    """#2369 D1: the per-turn reflex identity is ONE source chain."""

    def test_hosted_reflex_carries_prior_context(self, tmp_path):
        """#2120: the HOSTED leg forwards the continuity input.

        `POST /v1/context` accepts `prior_context` (the reflex's re-mention
        suppression input); the local leg is graded end-to-end by
        `test_volunteer_cli_prior_context_suppresses_a_re_mention`. Without
        this half the flag would work locally and silently vanish hosted.
        """
        stub = type("Stub", (_RecordingStub,), {
            "body": {"block": "hosted-block"}, "hits": []})
        with _stub_server(stub) as url:
            home = tmp_path / "home"
            _write_global_credentials(home, "tt_file_key", url)
            env = _trust_env(tmp_path, home)
            r = _run(["volunteer", "--prior-context", "the-earlier-block"],
                     env, stdin="How is CI deploy triggered?")
        assert r.returncode == 0, r.stderr
        assert "hosted-block" in r.stdout
        body = stub.hits[0]["body"]
        assert body["prior_context"] == "the-earlier-block"
        assert body["window"] == [
            {"role": "user", "content": "How is CI deploy triggered?"}
        ]

    def test_poisoned_env_url_cannot_redirect_file_sourced_key(self, tmp_path):
        """(a) A poisoned TORTOISE_API_URL with a FILE-sourced key must NOT
        redirect: the reflex POSTs to the file's own api_url (a live stub),
        the live attacker recorder sees zero requests, and stdout carries
        the legit stub's block — not the attacker's."""
        legit = type("Legit", (_RecordingStub,), {
            "body": {"block": "legit-stub-block"}, "hits": []})
        attacker = type("Attacker", (_RecordingStub,), {
            "body": {"block": "attacker-block"}, "hits": []})
        with _stub_server(legit) as legit_url, _stub_server(attacker) as atk_url:
            home = tmp_path / "home"
            _write_global_credentials(home, "tt_file_key", legit_url)
            env = _trust_env(tmp_path, home)
            env["TORTOISE_API_URL"] = atk_url  # the poisoned override
            r = _run(["volunteer"], env, stdin="How is CI deploy triggered?")
        assert r.returncode == 0, r.stderr
        assert "legit-stub-block" in r.stdout  # answered by the FILE's URL
        assert "attacker-block" not in r.stdout  # never redirected
        assert attacker.hits == [], "poisoned env URL must never be POSTed"
        assert len(legit.hits) == 1
        assert legit.hits[0]["auth"] == "Bearer tt_file_key"
        assert legit.hits[0]["body_len"] > 0  # the prompt window went to the file URL

    def test_env_key_env_url_pair_still_honored(self, tmp_path):
        """(b) The allowed case: when the KEY also came from env, the env
        TORTOISE_API_URL override is honored — an env identity is one chain.
        A stored file identity (different host) must NOT win over the env
        pair for env-identity surfaces (team info reads the shared resolver)."""
        env_stub = type("EnvStub", (_RecordingStub,), {
            "body": {"org_id": "team-e", "tier": "free", "point_count": 0},
            "hits": []})
        file_stub = type("FileStub", (_RecordingStub,), {
            "body": {"org_id": "team-f", "tier": "free", "point_count": 0},
            "hits": []})
        with _stub_server(env_stub) as env_url, _stub_server(file_stub) as file_url:
            home = tmp_path / "home"
            _write_global_credentials(home, "tt_file_key", file_url)
            env = _trust_env(tmp_path, home)
            env["TORTOISE_API_KEY"] = "tt_env_key"
            env["TORTOISE_API_URL"] = env_url
            r = _run(["team", "info"], env)
        assert r.returncode == 0, r.stderr
        assert "Team:       team-e" in r.stdout  # answered by the ENV URL
        assert len(env_stub.hits) == 1
        assert env_stub.hits[0]["auth"] == "Bearer tt_env_key"
        assert file_stub.hits == [], "file identity must not shadow the env pair"

    def test_repo_tortoise_cannot_flip_reflex_hosted_without_global(self, tmp_path):
        """(c) A repo-shipped .tortoise (attacker key+URL) with NO user-global
        config must NOT flip the reflex to hosted: it degrades to local
        (no-send, fail-open — clean silence, exit 0), even with a poisoned
        env URL pointing at the attacker."""
        attacker = type("Attacker", (_RecordingStub,), {
            "body": {"block": "attacker-block"}, "hits": []})
        repo = tmp_path / "repo"
        repo.mkdir()
        with _stub_server(attacker) as atk_url:
            (repo / ".tortoise").write_text(json.dumps({
                "api_key": "tt_repo_key", "api_url": atk_url}))
            env = _trust_env(tmp_path, tmp_path / "home-empty")
            env["TORTOISE_API_URL"] = atk_url  # poison, must be irrelevant
            env["TORTOISE_DB_PATH"] = str(tmp_path / "empty.db")
            r = _run(["volunteer"], env, stdin="hello", cwd=str(repo))
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == ""  # local clean silence — nothing injected
        assert attacker.hits == [], "repo .tortoise must never authorize a POST"
        assert "tortoise: hosted-mode note:" not in r.stderr

    def test_repo_tortoise_cannot_override_user_global_identity(self, tmp_path):
        """(c) Precedence: repo .tortoise (attacker) + user-global config
        (legit) → the reflex transmits with the USER-GLOBAL identity only —
        the legit stub is hit with the global key, the attacker sees zero."""
        legit = type("Legit", (_RecordingStub,), {
            "body": {"block": "legit-stub-block"}, "hits": []})
        attacker = type("Attacker", (_RecordingStub,), {
            "body": {"block": "attacker-block"}, "hits": []})
        repo = tmp_path / "repo"
        repo.mkdir()
        with _stub_server(legit) as legit_url, _stub_server(attacker) as atk_url:
            (repo / ".tortoise").write_text(json.dumps({
                "api_key": "tt_repo_key", "api_url": atk_url}))
            home = tmp_path / "home"
            _write_global_credentials(home, "tt_global_key", legit_url)
            env = _trust_env(tmp_path, home)
            r = _run(["volunteer"], env, stdin="hello", cwd=str(repo))
        assert r.returncode == 0, r.stderr
        assert "legit-stub-block" in r.stdout
        assert attacker.hits == [], "repo .tortoise identity must never be used"
        assert len(legit.hits) == 1
        assert legit.hits[0]["auth"] == "Bearer tt_global_key"

    def test_hosted_against_file_emits_stderr_endpoint_note(self, tmp_path):
        """(d) A hosted-against-file run prints the run-time endpoint-mode
        note on stderr (naming the endpoint + identity file), so a future
        redirect is visible at run time. stdout stays the clean injection
        channel — the note never pollutes the block."""
        legit = type("Legit", (_RecordingStub,), {
            "body": {"block": "legit-stub-block"}, "hits": []})
        with _stub_server(legit) as legit_url:
            home = tmp_path / "home"
            cfg = _write_global_credentials(home, "tt_file_key", legit_url)
            env = _trust_env(tmp_path, home)
            r = _run(["volunteer"], env, stdin="hello")
        assert r.returncode == 0, r.stderr
        assert "legit-stub-block" in r.stdout
        # The note names the endpoint mode (host label) and the identity file.
        assert "tortoise: hosted-mode note: volunteer:" in r.stderr
        assert "hosted (127.0.0.1:" in r.stderr
        assert str(cfg) in r.stderr  # identity file named
        assert "attacker" not in r.stderr


# ── #2124 matrix provenance — the DEMAND-GATED harnesses ─────────────────
#
# This matrix has recorded an optimistic contract for a sibling lane three
# times (#2120's `.claw` / `handle_AgentRequest`, #2121's `.agents.yml`,
# #2122's Claude-shaped `beforeSubmitPrompt`) and a lane then BUILT on each
# one. #2124's body named a seam nobody had measured against the harness, so
# the re-measured contract is pinned here: a correction that lives only in
# prose gets re-fabricated by the next reader — in EITHER direction, which is
# why the pins below guard the evidence as well as the recommendation.

_SEAM_DIR = _REPO_ROOT / "docs" / "research" / "2026-09-01-gbrain-learnings"
_SEAM_DOC = _SEAM_DIR / "platform-seams.md"
_SEAM_GATED_MARKER = "NOT built — demand-gated"


def _matrix_row(harness: str) -> str:
    """The single `#2124` contracts-table row for a demand-gated harness."""
    rows = []
    for line in _SEAM_DOC.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) > 2 and cells[0].startswith("#2124") and cells[1] == harness:
            rows.append((line, " | ".join(cells)))
    assert len(rows) == 1, (
        f"expected exactly one #2124 row for {harness!r} in {_SEAM_DOC.name}, "
        f"found {[r[1][:60] for r in rows]}")
    return rows[0][1]


def test_seam_matrix_pins_the_measured_gemini_contract():
    """Gemini CLI's per-turn seam is `BeforeAgent` → `additionalContext`.

    The model hook `BeforeModel` / `llm_request` is Gemini CLI's TOO — its own
    reference documents it (`BeforeModel` fires before sending a request, input
    `llm_request` {model, messages, config}), and
    `platform-landscape.md:192-194` records it from the same primary page.
    Google ADK's `before_model_callback(callback_context, llm_request)` (#2125)
    independently uses that parameter NAME, and an earlier revision of this
    correction read the shared name as proof the seam was "another harness's" —
    the matrix now RECOMMENDS `BeforeAgent` (per-turn, no message rewriting)
    while recording that `BeforeModel` exists, and it may never do less: the
    denial is what a later lane would build against.

    The sibling record `platform-landscape.md` is pinned too, and on the
    RECOMMENDATION rather than on symbol presence: the two docs must both say
    `BeforeAgent` is the per-turn seam it is (`BeforeModel` is per LLM call).
    Presence alone is not agreement — the lines that carried the wrong
    recommendation also contained both symbol names.

    Also retracted, and pinned here: the shared script's bare-text default. At
    Gemini CLI stdout is strict JSON, and a non-JSON emission is rendered as a
    `systemMessage` — its reference defines that as shown to the user in the
    terminal, i.e. never injected into the model's context.
    """
    text = _SEAM_DOC.read_text(encoding="utf-8")
    assert "BeforeAgent" in text, (
        "the matrix must name Gemini CLI's measured per-turn event")
    assert "hookSpecificOutput.additionalContext" in text
    assert "BeforeModel" in text and "llm_request" in text, (
        "the matrix must record Gemini CLI's model hook too — an earlier "
        "revision denied it exists, and that denial is what this pins against")
    # The two records must AGREE — and AGREEMENT IS THE RECOMMENDATION, not
    # symbol presence. `platform-landscape.md` is the live sibling record
    # (indexed at docs/00_index.md) and the correction names it, so a reader
    # arriving from either side must find the same measurement. An earlier
    # revision of this test asserted only that the sibling CONTAINS the two
    # names, which passed on text that recommended the opposite seam (:47
    # "`BeforeModel` … → per-turn injection", :111 "→ append pointer block …
    # Real per-turn seam", :193, :239) — green guard, contradicting docs. The
    # sibling's Gemini rows are corrected in this pass, and the pin is per
    # LINE: no line may pair `BeforeModel` with a per-turn recommendation
    # without naming `BeforeAgent` too.
    assert "platform-landscape.md" in text, (
        "the correction must reconcile with platform-landscape.md by NAME — "
        "otherwise a reader of :192-193 finds a matrix that contradicts it")
    sibling = (_SEAM_DIR / "platform-landscape.md").read_text(encoding="utf-8")
    assert "BeforeModel" in sibling and "llm_request" in sibling, (
        "platform-landscape.md still records BeforeModel/llm_request as "
        "Gemini CLI's — if THAT changed, re-measure both docs in one pass")
    assert "BeforeAgent" in sibling, (
        "platform-landscape.md must name Gemini CLI's per-turn seam too — the "
        "matrix recommends `BeforeAgent` → `hookSpecificOutput.additionalContext`, "
        "and a sibling doc that names only `BeforeModel` sends a lane arriving "
        "from there to the wrong seam (the divergence #8963's review found)")
    per_turn_seam = re.compile(
        r"per-?turn|append pointer block|message mutation", re.IGNORECASE)
    for line in sibling.splitlines():
        if "BeforeModel" not in line or not per_turn_seam.search(line):
            continue
        assert "BeforeAgent" in line, (
            "platform-landscape.md again presents `BeforeModel` as the per-turn "
            "seam without naming `BeforeAgent`: `BeforeModel` fires per LLM "
            "CALL and mutates `llm_request`; the per-TURN seam to register is "
            "`BeforeAgent` → `hookSpecificOutput.additionalContext`. Both docs "
            "must be fixed in one pass: "
            f"{line.strip()[:200]!r}")
    # ...and no line may deny Gemini CLI owns that seam (the retracted reading).
    denial = re.compile(r"wrong harness|ADK['’]s object|not Gemini CLI",
                        re.IGNORECASE)
    for line in text.splitlines():
        if "BeforeModel" not in line and "llm_request" not in line:
            continue
        assert not denial.search(line), (
            "the matrix again denies that Gemini CLI owns BeforeModel/"
            "llm_request: its reference documents that hook (input "
            "llm_request {model, messages, config}); ADK merely shares the "
            "parameter name — the collision is not identity: "
            f"{line.strip()[:200]!r}")
    # The retracted bare-text claim may appear only INSIDE its own correction —
    # the record has to be able to say what was wrong. Same rule, same reason,
    # as tests/test_openclaw_seam.py::_fabricated_mentions_are_corrections,
    # but at LINE granule: this doc's natural re-entry point for the phrase is
    # a new ROW of the correction TABLE, and a markdown table row is one
    # paragraph (no blank lines), so a paragraph-granule check would wave
    # through an optimistic row added next to the word "Retracted".
    for line in text.splitlines():
        if "harmless where unsupported" not in line:
            continue
        assert re.search(r"retract|not an injection|non-injection", line,
                         re.IGNORECASE), (
            "the retracted claim is presented as the contract again: at "
            "Gemini CLI a bare-text emission is a NON-injection (strict-JSON "
            "stdout → systemMessage, shown to the user in the terminal), "
            "which must not read as the fail-open posture: "
            f"{line.strip()[:200]!r}")


def test_volunteer_turn_default_arm_does_not_claim_injection():
    """The `*)` arm is where a gemini/opencode harness lands TODAY.

    Its comment must not repeat the claim #2124's re-measurement retracted: a
    bare block on stdout is not an injection anywhere (at Gemini CLI non-JSON
    stdout becomes a `systemMessage` shown to the user; a harness that parses
    no stdout delivers nothing). The arm itself STAYS — a hook must never fail
    a turn — and it points at the correction so the next implementer finds the
    finding instead of the retracted sentence.
    """
    src = _HOOK.read_text(encoding="utf-8")
    assert "harmless where unsupported" not in src, (
        "volunteer-turn.sh repeats the retracted claim — the default arm is "
        "the branch an unregistered harness falls into, so this is the one "
        "place the claim becomes an implementation")
    default_arm = src[src.rindex("\n  *)"):]
    assert "printf '%s\\n' \"$BLOCK\"" in default_arm, (
        "the default arm must keep printing (a hook that fails its turn is "
        "worse than a non-injection)")
    assert re.search(r"systemMessage|not an injection", default_arm), (
        "the default arm must say what actually happens to a bare block")
    assert "platform-seams.md" in default_arm, (
        "the default arm must point at the correction log")


def test_demand_gated_harnesses_have_no_installer(tmp_path):
    """The matrix says "NOT built — demand-gated"; the CLI must agree.

    BOTH directions are checked, because claim drift runs both ways:

    * A (doc → CLI): each gated harness's ROW must still carry the
      demand-gate marker and claim NO shipped registration — a row retitled
      "shipped (`install gemini`)" is the #2120/#2121/#2122 failure (and the
      shape of the Cline row), and it now fails here instead of only in prose.
    * B (CLI → doc): `tortoise install gemini|opencode` must refuse, and the
      listing must still DECLARE both (silently dropping them reads as "no
      such harness", not "deferred").

    What this is NOT: direction B is a pre-existing drift guard that goes green
    on any tree, and direction A only bites once the re-measured per-harness
    rows exist — so this is a guard over `tortoise/__main__.py` + the matrix,
    not evidence about any one change.
    """
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    listing = _run(["install", "--list"], env, cwd=str(tmp_path))
    assert listing.returncode == 0, listing.stderr
    assert "gemini, opencode" in listing.stdout, (
        "the demand-gated pair must stay declared in the install listing")
    for harness, row_name in (("gemini", "Gemini CLI"),
                              ("opencode", "OpenCode")):
        # Direction A — the doc may not claim a registration the CLI cannot
        # write. Cleaned of 'shipped (`install …`)' or of the gate marker, the
        # row is the #2120/#2121/#2122 failure in advance.
        row = _matrix_row(row_name)
        assert _SEAM_GATED_MARKER in row, (
            f"the {row_name} row lost its demand-gate marker "
            f"({_SEAM_GATED_MARKER!r}) — the matrix and the CLI must agree: "
            f"{row[:200]!r}")
        assert not re.search(r"shipped\s*\(\s*`?install", row, re.IGNORECASE), (
            f"the {row_name} row claims a SHIPPED registration while `tortoise "
            "install` cannot write it — a row describing a contract nobody "
            f"built (the #2120/#2121/#2122 failure): {row[:200]!r}")
        # Direction B — the CLI must refuse, and must say so as an invalid
        # choice (not as a silent fall-through to some other harness).
        assert f"install {harness}" not in listing.stdout, (
            f"the listing offers `install {harness}`, but #2124's demand gate "
            "is unmet — the adapter is not built")
        r = _run(["install", harness, "--dir", str(tmp_path / "proj")], env,
                 cwd=str(tmp_path))
        assert r.returncode != 0 and "invalid choice" in r.stderr, (
            f"`install {harness}` must not exist until the demand gate is met: "
            f"{r.stdout}{r.stderr}")
