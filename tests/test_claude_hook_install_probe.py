"""#3755 — session-start.sh must fire the install-probe beacon even when the
memory digest fails.

``tortoise/claude-hooks/session-start.sh`` does two independent things:

  1. the memory digest  — ``tortoise context`` (best-effort context injection)
  2. the install-probe beacon — ``tortoise session probe --harness claude``
     (the server-visible ``install_probe_claude`` signal the dashboard reads)

Before #3755 the digest was written ``... 2>/dev/null || exit 0`` — so a
busy/unreachable embedded store (the common case that ``2>/dev/null`` hides)
ended the script BEFORE line 38's probe ever ran, and install telemetry
silently stayed ``None``. The digest and the probe are independent; only the
digest is best-effort.

These tests EXECUTE the hook (bash, subprocess) with a failing ``tortoise
context`` and assert the probe still fired. The regression lives in the
control flow, so a grep of the file cannot see it — the hook must actually
run.

Both discovery branches are covered, because both carried ``|| exit 0``:
  - installed-bin branch (``tortoise`` on PATH)
  - source-tree fallback (no ``tortoise`` on PATH → ``TORTOISE_SRC_DIR``)

And the documented contract is pinned: the hook ALWAYS exits 0 — session
start is never blocked by either step.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "tortoise" / "claude-hooks"
SESSION_START = HOOKS_DIR / "session-start.sh"

PROBE_CALL = "session probe --harness claude"
# Printed by a SUCCESSFUL digest: stdout is what Claude Code injects, so the
# hook must keep forwarding it (the fix must not silence the digest while
# un-coupling it from the probe).
DIGEST_MARKER = "TORTOISE-DIGEST"

pytestmark = pytest.mark.skipif(
    not SESSION_START.exists(), reason="claude-hooks script not present")


def _write_mock_tortoise(bindir: Path, log: Path, context_rc: int) -> None:
    """A fake ``tortoise`` on PATH: logs every invocation, and exits
    ``context_rc`` for ``context`` (the digest) while succeeding for
    ``session probe`` (the beacon). A successful digest prints
    ``DIGEST_MARKER`` to stdout — the injection contract the hook must keep."""
    bindir.mkdir(parents=True, exist_ok=True)
    mock = bindir / "tortoise"
    mock.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$@" >> "{log}"\n'
        'if [ "$1" = "context" ]; then\n'
        f"  [ {context_rc} -eq 0 ] && echo '{DIGEST_MARKER}'\n"
        '  echo "embedded store busy" >&2\n'
        f"  exit {context_rc}\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8")
    mock.chmod(mock.stat().st_mode | stat.S_IEXEC)


def _write_fake_source_tree(src_dir: Path, log: Path, context_rc: int) -> None:
    """A fake checkout for the source-tree fallback: ``<src>/tortoise/__main__.py``
    with a ``main(argv)`` that logs argv, fails for ``context`` (the digest),
    and succeeds otherwise (the probe)."""
    pkg = src_dir / "tortoise"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import pathlib\n"
        f"_LOG = pathlib.Path({str(log)!r})\n"
        "def main(argv):\n"
        "    with _LOG.open('a') as f:\n"
        "        f.write(' '.join(argv) + chr(10))\n"
        f"    return {context_rc} if argv and argv[0] == 'context' else 0\n",
        encoding="utf-8")


def _run_hook(path: str, extra_env: dict | None = None,
              home: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PATH"] = path
    env.pop("TORTOISE_SRC_DIR", None)
    env.pop("TORTOISE_BIN", None)
    if home is not None:
        # #3797: the shipped hook now writes a local ``hook-run`` observation,
        # so a test that drives the REAL hook must never let it land in the
        # developer's own ``$HOME`` (#3721's trap).
        env["HOME"] = str(home)
        env["TORTOISE_IMPORT_RECEIPT_DIR"] = str(home / "receipts")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SESSION_START)], input="", capture_output=True, text=True,
        env=env, timeout=60)


def _path_without_tortoise() -> str:
    """PATH with no ``tortoise`` executable — forces the source fallback.

    Keeps every existing entry that does not contain a ``tortoise`` binary
    (so ``python3``/``dirname``/``bash`` resolve), and strips any that do.
    Used with ``TORTOISE_SRC_DIR`` so the fallback branch is exercised
    deterministically even on a machine with an installed ``tortoise``."""
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and (Path(entry) / "tortoise").exists():
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _path_with_tortoise(bindir: Path) -> str:
    """PATH where the mock ``tortoise`` wins, with the rest of PATH intact so
    ``bash`` (subprocess program lookup) and shell helpers still resolve."""
    return os.pathsep.join([str(bindir), _path_without_tortoise()])


def test_probe_fires_when_context_fails(tmp_path):
    """#3755 — the beacon fires when the digest fails (installed-bin branch).

    A failing ``tortoise context`` (busy embedded store) must not exit the
    script: ``session probe --harness claude`` must still be invoked and the
    hook must exit 0."""
    log = tmp_path / "calls.log"
    bindir = tmp_path / "bin"
    _write_mock_tortoise(bindir, log, context_rc=1)

    r = _run_hook(_path_with_tortoise(bindir), home=tmp_path)

    assert r.returncode == 0, f"hook must exit 0 (stderr: {r.stderr})"
    calls = log.read_text(encoding="utf-8")
    assert "context" in calls, f"digest should have been attempted: {calls!r}"
    assert PROBE_CALL in calls, (
        "install-probe beacon did not fire after a failing `tortoise context` "
        f"(#3755): {calls!r}")


def test_probe_fires_when_context_fails_source_fallback(tmp_path):
    """#3755 — same regression, source-tree fallback branch (no ``tortoise``
    on PATH): a failing ``main(['context'])`` must still reach
    ``main(['session', 'probe', '--harness', 'claude'])``."""
    log = tmp_path / "calls.log"
    src = tmp_path / "src"
    _write_fake_source_tree(src, log, context_rc=1)

    r = _run_hook(_path_without_tortoise(),
                  extra_env={"TORTOISE_SRC_DIR": str(src)}, home=tmp_path)

    assert r.returncode == 0, f"hook must exit 0 (stderr: {r.stderr})"
    calls = log.read_text(encoding="utf-8")
    assert "context" in calls, f"fallback digest should have been run: {calls!r}"
    assert "session probe --harness claude" in calls, (
        "install-probe beacon did not fire after a failing fallback digest "
        f"(#3755): {calls!r}")


def test_digest_and_probe_both_fire_on_success(tmp_path):
    """The happy path is unchanged: digest stdout is forwarded (Claude injects
    it) AND the beacon fires, exit 0."""
    log = tmp_path / "calls.log"
    bindir = tmp_path / "bin"
    _write_mock_tortoise(bindir, log, context_rc=0)

    r = _run_hook(_path_with_tortoise(bindir), home=tmp_path)

    assert r.returncode == 0, f"hook must exit 0 (stderr: {r.stderr})"
    calls = log.read_text(encoding="utf-8")
    assert "context" in calls and PROBE_CALL in calls, calls
    # The digest is still forwarded to stdout (Claude Code injects it).
    assert DIGEST_MARKER in r.stdout, (
        f"digest stdout must still be forwarded for injection: {r.stdout!r}")


# ── #16791: the capture gate must fail CLOSED when settings cannot be read ─
# `tortoise record off --harness claude` leaves session-start.sh installed and
# sets capture.harnesses.claude=false in ~/.tortoise/settings.json. When that
# settings file exists but cannot be read (no interpreter, or malformed JSON),
# the opt-out cannot be confirmed — firing the install-probe past it would be
# a fail-open. These tests run an INSTALLED copy of the hook (so the repo's
# ``../..`` last-resort module candidate cannot resolve to a checkout with a
# ``.venv``) under a MINIMAL env (so no ambient VIRTUAL_ENV/PYTHON_BIN can
# satisfy the interpreter-unavailable branch).


def _installed_session_start(home: Path) -> Path:
    """Copy the shipped hook to an installed path (``~/.claude/hooks/…``).

    Running the repo copy would let the hook's LAST-RESORT
    ``$(dirname $0)/../..`` module candidate resolve to THIS checkout — which
    carries a ``.venv`` with a real ``python``/``tortoise`` — so the
    interpreter-unavailable branch could never be reached. From the installed
    path ``../..`` is ``$HOME``, which has no ``tortoise/`` package."""
    dst = home / ".claude" / "hooks" / "session-start.sh"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(SESSION_START.read_bytes())
    dst.chmod(dst.stat().st_mode | stat.S_IEXEC)
    return dst


def _bare_tool_path(bindir: Path) -> Path:
    """A PATH of only the shell utilities the hook needs (no ``tortoise``).

    Symlinks every needed tool into ``bindir``; a caller that needs a MISSING
    interpreter removes ``bindir/python3`` afterward."""
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in ("bash", "cat", "date", "dirname", "env", "head", "mkdir",
                 "nohup", "pwd", "sed", "tr", "python3"):
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            (bindir / tool).symlink_to(real)
    return bindir


def _python3_shim(bindir: Path) -> Path:
    """A working ``python3`` (symlinked to THIS test process's interpreter)."""
    shim = bindir / "python3"
    if not shim.exists():
        shim.symlink_to(sys.executable)
    return shim


def _run_installed_hook(hook: Path, *, home: Path, path: str,
                        extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """Run an INSTALLED hook under a MINIMAL env (no ambient vars leak in).

    The minimal env is load-bearing: the interpreter-unavailable branch must
    not be satisfied by an inherited ``VIRTUAL_ENV``/``PYTHON_BIN``."""
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(home),
        "PATH": path,
        "TMPDIR": str(home / "tmp"),
        "TORTOISE_IMPORT_RECEIPT_DIR": str(home / "state" / "import-receipts"),
    }
    if extra_env:
        for key, value in extra_env.items():
            env[key] = value
    return subprocess.run(
        ["/bin/bash", str(hook)], input="", capture_output=True, text=True,
        env=env, timeout=60)


def _settings_json(home: Path, content: str) -> None:
    """Plant ``~/.tortoise/settings.json`` under the test ``home``."""
    cfg = home / ".tortoise" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(content, encoding="utf-8")


def test_probe_gate_fails_closed_when_no_interpreter_can_read_settings(tmp_path):
    """#16791 — settings.json exists but no Python resolves → probe stays OFF.

    When settings.json exists but no interpreter can read it, the user's
    `record off --harness claude` cannot be confirmed. Failing open fired the
    install probe past an explicit opt-out; the gate must fail closed.

    Mutation: revert the `[ -z "$py" ]` arm in
    `_tortoise_claude_capture_enabled` to `return 0` — the probe fires and
    `PROBE_CALL` appears in the log, REDing the assertion below."""
    home = tmp_path / "home"
    home.mkdir()
    hook = _installed_session_start(home)
    _settings_json(home, '{"capture": {"harnesses": {"claude": false}}}')

    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _write_mock_tortoise(bindir, log, context_rc=0)
    _bare_tool_path(bindir)
    (bindir / "python3").unlink()

    r = _run_installed_hook(hook, home=home, path=str(bindir))

    assert r.returncode == 0, f"hook must exit 0 (stderr: {r.stderr})"
    calls = log.read_text(encoding="utf-8")
    assert "context" in calls, (
        f"the digest must still run (injection is decoupled): {calls!r}")
    assert PROBE_CALL not in calls, (
        "an unreadable settings gate must fail closed, not fire the probe "
        f"(#16791): {calls!r}")


def test_probe_gate_fails_closed_on_malformed_settings(tmp_path):
    """#16791 — a malformed settings.json cannot confirm an opt-out → OFF.

    Mutation: revert the `except Exception:` arm in
    `_tortoise_claude_capture_enabled` to `raise SystemExit(0)` — the probe
    fires past an unparseable gate and `PROBE_CALL` appears in the log."""
    home = tmp_path / "home"
    home.mkdir()
    hook = _installed_session_start(home)
    _settings_json(home, "{not valid json")

    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _write_mock_tortoise(bindir, log, context_rc=0)
    _python3_shim(bindir)

    r = _run_installed_hook(hook, home=home,
                            path=f"{bindir}:/usr/bin:/bin")

    assert r.returncode == 0, f"hook must exit 0 (stderr: {r.stderr})"
    calls = log.read_text(encoding="utf-8")
    assert "context" in calls, (
        f"the digest must still run (injection is decoupled): {calls!r}")
    assert PROBE_CALL not in calls, (
        "an unreadable settings gate must fail closed, not fire the probe "
        f"(#16791): {calls!r}")
