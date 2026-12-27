"""#3819 — the shipped Cursor capture hook (`tortoise/cursor-hooks/session-end.sh`).

These tests drive the REAL script with a controlled PATH, HOME and a fake
`tortoise` on PATH, and assert the resolved outcome: the argv the capture step
receives, the transcript fallback, the fail-open exits, and — load-bearing —
that the hook DETACHES.

Cursor's `onWillShutdown` JOINS the sessionEnd hook promise, so a hook that
performs the capture POST synchronously DELAYS the app quitting by the POST
duration (~1–10 s). The shipped hook must therefore return immediately and let
a detached worker do the slow POST — exactly the shape the Codex seam needed
for its measured ~1 s budget.

Every docstring names the mutation that turns it RED.
"""
from __future__ import annotations

import json
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import time
import warnings
from pathlib import Path

import pytest

from tortoise import hook_install
from tortoise.capture_install import install_capture
from tortoise.hook_install import count_canonical_markers, read_hook_version

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh"
SESSION_START_HOOK = (REPO_ROOT / "tortoise" / "cursor-hooks"
                      / "session-start.sh")
POST_TOOL_HOOK = (REPO_ROOT / "tortoise" / "cursor-hooks"
                  / "post-tool-use.sh")
VERSION_MARKER = "# tortoise-hook-version: 14"

#: How long a DETACHED worker may take to reach its own completion event.
#:
#: Identical in shape (and for the same measured reason) to
#: `tests/test_codex_capture_hook.py::_WORKER_DEADLINE_S`, whose note carries the
#: full provenance: the worker is a `nohup … &` grandchild, so its arrival time
#: is set by the RUNNER, not by the hook. This seam did not red on run
#: 42006117288, but it carries the SAME 10-12 s spawn-latency bounds, so leaving
#: it behind would just move the next false red into this file. The
#: `elapsed < 2.5` mutant detector is NOT widened.
_WORKER_DEADLINE_S = 60.0

#: The machine's REAL home, resolved from the password database — NOT from
#: ``$HOME``, which tests monkeypatch.  ``~/.cursor`` under this path is the
#: live Cursor store; no test may read or write it.
_REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_REAL_CURSOR = _REAL_HOME / ".cursor"

#: A REAL Cursor 3.20.21 agent transcript captured on this machine
#: (2026-09-18, `~/.cursor/projects/empty-window/agent-transcripts/
#: 86bd7492-46a1-4bee-a91f-0a4ea4a10ee1/…jsonl`). The ONE redaction is the
#: live API key the composer draft happened to contain (`tt_…` →
#: ``<REDACTED-API-KEY>``); every other byte is as Cursor wrote it. It is a
#: captured artifact, not a hand-planted fixture written to match the parser.
REAL_TRANSCRIPT = (
    REPO_ROOT / "tests" / "fixtures" / "cursor"
    / "agent-transcript-86bd7492.jsonl")


def _fake_tortoise(bindir: Path, log: Path, *, sleep_s: float = 0.0) -> None:
    """A `tortoise` that records its argv (and a DONE marker after ``sleep_s``)."""
    script = bindir / "tortoise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'sleep {sleep_s}\n'
        f'printf "%s\\n" "$@" >> {log}\n'
        f'echo DONE >> {log}\n',
        encoding="utf-8",
    )
    script.chmod(0o755)


def _install_fake_nohup(bindir: Path) -> Path:
    """A `nohup` shim that records every worker spawn AND its exit.

    The synchronous hook hands off by `nohup "$SELF" --worker &`; recording
    that call is the only way to observe "was a worker spawned at all?" — the
    capture log can be silent because the WORKER bailed on a later guard
    (a different defect than the hook spawning one it should not have).

    The shim deliberately does NOT `exec` the real `nohup`: it waits for it,
    then records ``NOHUP-DONE``. That marker is the worker's completion EVENT,
    which is what the negative tests ("the worker captured nothing") actually
    need — waiting on the clock instead made them guess.
    """
    log = bindir / "nohup.log"
    script = bindir / "nohup"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "NOHUP %s\\n" "$*" >> {log}\n'
        '/usr/bin/nohup "$@"\n'
        f'printf "NOHUP-DONE\\n" >> {log}\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return log


def _wait_for_worker(nohup_log: Path, timeout: float = _WORKER_DEADLINE_S) -> None:
    """Bounded wait for the detached worker to EXIT.

    ``NOHUP-DONE`` (written by the fake `nohup` shim once the real one
    returns) is the completion event; a deadline plus a legible message keeps
    a wedged worker a failure rather than a hang.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if nohup_log.exists() and "NOHUP-DONE" in nohup_log.read_text(
                encoding="utf-8"):
            return
        time.sleep(0.05)
    raise AssertionError(f"the detached capture worker never exited: {nohup_log}")


def _assert_no_worker_spawned(bindir: Path, settle: float = 1.0) -> None:
    """The parent must NOT spawn the detached worker.

    A negative cannot be confirmed by an event, so bound the window — but
    ASSERT INSIDE it rather than sleeping and asserting after: the shim records
    `NOHUP` within milliseconds of the fork, so a real spawn is caught, whereas
    a sleep-then-assert goes blind the instant it expires (a mutation that adds
    the spawn is silently green if it lands after the sleep).
    """
    log = bindir / "nohup.log"
    deadline = time.monotonic() + settle
    while time.monotonic() < deadline:
        assert not log.exists(), (
            "the hook spawned the detached capture worker it must skip")
        time.sleep(0.05)


def _run_hook(stdin_json: str, *, home: Path, bindir: Path, timeout: float = 15,
              extra_env: dict[str, str] | None = None):
    _install_fake_nohup(bindir)
    env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        # The module fallback must not accidentally find a real checkout.
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
    }
    env.update(extra_env or {})
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    proc = subprocess.run(
        ["/bin/bash", str(HOOK)],
        input=stdin_json,
        text=True,
        capture_output=True,
        env=env,
        timeout=timeout,
    )
    return proc, time.monotonic() - start


def _wait_for_done(log: Path, timeout: float = _WORKER_DEADLINE_S) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and "DONE" in log.read_text(encoding="utf-8"):
            return
        time.sleep(0.1)
    raise AssertionError(f"the detached capture did not complete: {log}")


def test_hook_artifact_carries_the_version_marker():
    """The install contract is one marker, column-0, one per file, and ONE
    generation for the whole Cursor seam.

    Mutation: delete the ``# tortoise-hook-version: <N>`` marker from the shipped hook — the
    install then has no generation to compare and this REDs; give the two
    script files different numbers — ``contract_version`` collapses to ``None``
    and the generation pin REDs."""
    for path in (HOOK, SESSION_START_HOOK, POST_TOOL_HOOK):
        text = path.read_text(encoding="utf-8")
        assert text.startswith(f"#!/usr/bin/env bash\n{VERSION_MARKER}\n"), (
            path, text[:120])
        assert read_hook_version(path) == 14, path
        assert count_canonical_markers(path) == 1, (
            "exactly one column-0 marker (an in-body mention is not a "
            f"declaration): {path}")
    assert hook_install.contract_version(
        hook_install.get_layout("cursor")) == 14, (
        "Cursor grades its seam as ONE generation — all scripts must agree")


def test_no_cursor_test_can_reach_the_real_cursor_store(tmp_path, monkeypatch):
    """The hermeticity guard must observe the PROPERTY, not a fixture-set
    sentinel.  An earlier version asserted ``TORTOISE_TEST_CURSOR_HOME_SCRUBBED``
    — a value the autouse fixture itself sets — which proves the fixture ran
    and says nothing about scope; nothing about it could go red for a real
    hermeticity defect.

    This asserts the property instead: with ``HOME`` under the tmp tree and an
    ambient ``CURSOR_HOME`` deliberately pointed at the LIVE ``~/.cursor``
    (resolved from the password database, not from the monkeypatched ``$HOME``),
    the resolved root and the real install stay under the tmp tree, and the
    live store is never the resolution target.

    Mutation: give the cursor layout a ``root_env`` (or make
    ``cursor_home``/``default_root`` consult ``CURSOR_HOME``) — the ambient
    value below becomes the resolved root, it escapes the tmp tree, and this
    REDs.  (Un-scrubbing the fixture alone cannot RED it, which is exactly why
    the sentinel form was vacuous.)"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CURSOR_HOME", str(_REAL_CURSOR))

    layout = hook_install.get_layout("cursor")
    resolved = hook_install.default_root(layout, Path.home())
    assert resolved == home / ".cursor", (
        f"an ambient CURSOR_HOME moved the cursor root to {resolved}")
    assert resolved != _REAL_CURSOR and _REAL_HOME not in resolved.parents, (
        f"the cursor root escaped the tmp tree: {resolved}")
    assert layout.root_env is None, "Cursor has no config-dir env var"

    assert install_capture("cursor", home=Path.home()).ok
    assert (home / ".cursor" / "hooks.json").is_file()
    assert not (tmp_path / "elsewhere").exists()


def test_hook_detaches_so_cursor_shutdown_cannot_kill_the_capture(tmp_path):
    """Cursor's `onWillShutdown` JOINS the sessionEnd hook, so the hook must
    return immediately and the capture must complete AFTER the parent exits.

    Mutation: drop the trailing ``&``/``disown`` (run the capture
    synchronously) — the hook blocks for the capture's duration, Cursor waits
    on it, and ``elapsed`` fails its bound."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log, sleep_s=4.0)
    transcript = tmp_path / "agent.jsonl"
    transcript.write_text(
        '{"role":"user","message":{"content":[{"type":"text","text":"hi"}]}}\n',
        encoding="utf-8")

    proc, elapsed = _run_hook(
        json.dumps({"conversation_id": "c-1", "session_id": "c-1",
                    "transcript_path": str(transcript),
                    "reason": "window_close", "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr
    assert elapsed < 2.5, (
        f"the hook blocked for {elapsed:.1f}s — Cursor JOINS this promise on "
        "shutdown, so a synchronous capture delays quitting by the POST")
    assert not log.exists(), "the capture finished before the hook returned"

    _wait_for_done(log)
    assert "DONE" in log.read_text(encoding="utf-8"), (
        "the detached worker did not survive the hook's exit")


def test_hook_files_the_real_transcript_with_harness_cursor_and_the_session_id(tmp_path):
    """The capture step is `sessions import --harness cursor` with the REAL
    session_id as the idempotency key.

    Mutation: hardcode ``--harness claude`` (or drop ``--session-id``) — the
    server files the session under the wrong bucket / loses convergence and
    this REDs."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)
    transcript = tmp_path / "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")

    proc, _ = _run_hook(
        json.dumps({"conversation_id": "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1",
                    "session_id": "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1",
                    "transcript_path": str(transcript),
                    "reason": "user_close", "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr

    _wait_for_done(log)
    argv = [t for t in log.read_text(encoding="utf-8").split() if t != "DONE"]
    assert argv == ["sessions", "import", "--file", str(transcript),
                    "--harness", "cursor", "--session-id",
                    "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1"], argv


def test_real_transcript_parses_and_imports_through_the_real_cli(tmp_path, monkeypatch):
    """The seam's load-bearing link: the REAL `parse_cursor` over a REAL Cursor
    agent transcript, driven through the REAL `tortoise sessions import
    --harness cursor` path. Every other test here stubs `tortoise` on PATH, so
    a `parse_cursor` that returned 0 turns (or a rejected `--harness cursor` /
    `--session-id`, or a wrong endpoint) would leave them all green.

    Uses the captured transcript in tests/fixtures/cursor/ (see
    ``REAL_TRANSCRIPT``), copied into a tmpdir so the test never mutates the
    live Cursor store.

    Mutation: make ``parse_cursor`` return ``[]`` — the real-turn assertion
    REDs."""
    from types import SimpleNamespace
    from unittest import mock

    from tortoise.__main__ import _cmd_sessions_import
    from tortoise.session_import import parse_transcript

    assert REAL_TRANSCRIPT.is_file(), (
        f"the captured real transcript is missing: {REAL_TRANSCRIPT}")
    transcript = tmp_path / REAL_TRANSCRIPT.name
    transcript.write_bytes(REAL_TRANSCRIPT.read_bytes())

    # 1. The REAL parser over the REAL transcript.
    turns = parse_transcript(str(transcript), "cursor")
    assert turns, "parse_cursor returned no turns for a real Cursor transcript"
    assert turns[0]["role"] == "user"

    # 2. The REAL CLI path, with only the network transport stubbed (a receipt
    # is a 2xx server fact; `_cmd_sessions_import` builds the request for real).
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_test")
    # #3615: capture is gated on EXPLICIT consent — a credential is not consent.
    # This test exercises the real import path, so opt in.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(tmp_path / "receipts"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    captured: dict = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"session_id": "s-cursor-real"}'

    def _fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode())
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        return _Resp()

    args = SimpleNamespace(
        file=str(transcript), harness="cursor",
        session_id="86bd7492-46a1-4bee-a91f-0a4ea4a10ee1")
    with mock.patch("urllib.request.urlopen", _fake_urlopen):
        rc = _cmd_sessions_import(args)

    assert rc == 0
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/v1/sessions"), captured["url"]
    assert captured["payload"]["harness"] == "cursor"
    assert captured["payload"]["session_id"] == (
        "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1")
    assert captured["payload"]["conversation"] == turns
    receipts = list((tmp_path / "receipts").glob("*.json"))
    assert len(receipts) == 1, receipts


def test_hook_resolves_the_agent_transcripts_fallback_when_path_is_null(tmp_path):
    """`transcript_path` is NULL when the user disabled transcripts. The hook
    must fall back to Cursor's machine-local store —
    ``~/.cursor/projects/<mangled-workspace>/agent-transcripts/<mangled-id>/
    <mangled-id>.jsonl`` (bundle: ``$5i`` / ``hCf``) — and file THAT.

    Mutation: drop the fallback resolver — the null-path worker exits 0 and
    the capture log stays empty, REDing the argv assertion."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    game_id = "abc-123-def"
    project = Path("/tmp/My Project/scratch")
    mangled_project = "tmp-My-Project-scratch"
    transcripts = (home / ".cursor" / "projects" / mangled_project
                   / "agent-transcripts" / game_id)
    transcripts.mkdir(parents=True)
    transcript = transcripts / f"{game_id}.jsonl"
    transcript.write_text(
        '{"role":"user","message":{"content":[{"type":"text","text":"hi"}]}}\n',
        encoding="utf-8")

    proc, _ = _run_hook(
        json.dumps({"conversation_id": game_id, "session_id": game_id,
                    "transcript_path": None, "reason": "window_close",
                    "hook_event_name": "sessionEnd",
                    "workspace_roots": [str(project)]}),
        home=home, bindir=bindir,
        extra_env={"CURSOR_PROJECT_DIR": str(project)})
    assert proc.returncode == 0, proc.stderr

    _wait_for_done(log)
    argv = [t for t in log.read_text(encoding="utf-8").split() if t != "DONE"]
    assert argv == ["sessions", "import", "--file", str(transcript),
                    "--harness", "cursor", "--session-id", game_id], argv


def _write_cursor_pair(tmp_path, sid: str):
    """A `.txt` and a `.jsonl` for the SAME conversation, both on disk.

    Cursor writes both for a conversation (bundle: ``joinPath(n, v, `${v}.txt`)``
    next to ``joinPath(n, v, `${v}.jsonl`)``), so "which one does the hook
    read?" is a real, reachable question — not a hypothetical.
    """
    txt = tmp_path / f"{sid}.txt"
    jsonl = tmp_path / f"{sid}.jsonl"
    txt.write_text(
        "USER: hi\nASSISTANT: hello\n", encoding="utf-8")  # not JSONL
    jsonl.write_text(
        '{"role":"user","message":{"content":[{"type":"text",'
        '"text":"hi"}]}}\n', encoding="utf-8")
    return txt, jsonl


def _capture_argv(log: Path) -> list[str]:
    """The capture argv the fake `tortoise` recorded ("DONE" stripped)."""
    return [t for t in log.read_text(encoding="utf-8").split() if t != "DONE"]


def test_hook_uses_cursor_transcript_path_when_the_payload_transcript_is_null(tmp_path):
    """Cursor hands `sessionEnd` the transcript in TWO places and they can
    disagree.  `executeHookForStep` computes the payload's ``transcript_path``
    with ``preferJsonl = (stop || subagentStop)`` — FALSE for sessionEnd — so
    `getTranscriptPath` walks ``['txt','jsonl']`` and can hand the hook a
    `.txt`; `_buildHookEnvironment` computes ``CURSOR_TRANSCRIPT_PATH`` with
    ``preferJsonl=true`` → ``['jsonl','txt']``.  When the payload's own path is
    ``null`` (transcripts off for the composer), the env var is the ONLY way a
    JSONL transcript can be found at all.

    A `.txt` fed to the JSONL parser (`parse_cursor`) yields 0 turns, so a
    capture that resolved one would file nothing while the hook still exits 0
    — the silent no-capture this seam exists to prevent.

    Mutation: drop the ``$CURSOR_TRANSCRIPT_PATH`` candidate from the hook's
    candidate list.  This payload carries ``transcript_path: null`` and no
    store entry exists under the tmp ``HOME``, so NO candidate remains, no
    capture runs, the fake `tortoise` never writes its log, and
    ``_wait_for_done`` REDs.  (A non-null payload ``.txt`` normalises to the
    SAME ``.jsonl`` sibling, so that shape left the argv unchanged and pinned
    nothing — which is why this test uses the env-only shape.)"""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    sid = "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1"
    _txt, jsonl = _write_cursor_pair(tmp_path, sid)

    proc, _ = _run_hook(
        json.dumps({"conversation_id": sid, "session_id": sid,
                    "transcript_path": None, "reason": "window_close",
                    "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir,
        extra_env={"CURSOR_TRANSCRIPT_PATH": str(jsonl)})
    assert proc.returncode == 0, proc.stderr

    _wait_for_done(log)
    argv = _capture_argv(log)
    assert argv == ["sessions", "import", "--file", str(jsonl),
                    "--harness", "cursor", "--session-id", sid], argv


def test_hook_resolves_a_txt_payload_to_its_jsonl_sibling(tmp_path):
    """A Cursor build that exports NO ``CURSOR_TRANSCRIPT_PATH`` still hands
    the sessionEnd payload a `.txt`-preferred path.  With no env var to
    correct it, the hook must resolve the `.jsonl` SIBLING itself — Cursor
    writes both next to each other — rather than feed the `.txt` to the JSONL
    parser.

    Mutation: drop the extension-normalising sibling resolution — the argv
    names the `.txt` and this REDs."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    sid = "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1"
    txt, jsonl = _write_cursor_pair(tmp_path, sid)
    assert txt.is_file() and jsonl.is_file()

    proc, _ = _run_hook(
        json.dumps({"conversation_id": sid, "session_id": sid,
                    "transcript_path": str(txt), "reason": "window_close",
                    "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr

    _wait_for_done(log)
    argv = _capture_argv(log)
    assert argv == ["sessions", "import", "--file", str(jsonl),
                    "--harness", "cursor", "--session-id", sid], argv


def test_hook_never_feeds_a_txt_transcript_to_the_jsonl_parser(tmp_path):
    """A `.txt` with NO `.jsonl` sibling anywhere is a clean no-op, never a
    capture call.  ``parse_cursor`` over a `.txt` returns 0 turns, which the
    hook's mandatory `exit 0` would present as a successful capture while
    nothing was filed — the exact silent no-capture this seam exists to
    prevent.  Refusing to hand a non-JSONL file to the JSONL parser is what
    makes the failure impossible rather than merely unlikely.

    Mutation: let the payload's `.txt` through to `sessions import` (drop the
    extension guard) — the fake `tortoise` is invoked with ``--file <…>.txt``
    and this REDs."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    sid = "86bd7492-46a1-4bee-a91f-0a4ea4a10ee1"
    txt = tmp_path / f"{sid}.txt"
    txt.write_text("USER: hi\nASSISTANT: hello\n", encoding="utf-8")
    assert not (tmp_path / f"{sid}.jsonl").exists()

    proc, _ = _run_hook(
        json.dumps({"conversation_id": sid, "session_id": sid,
                    "transcript_path": str(txt), "reason": "window_close",
                    "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr
    _wait_for_worker(bindir / "nohup.log")
    assert not log.exists(), (
        "a `.txt` transcript was handed to the JSONL parser — parse_cursor "
        "returns 0 turns and the capture files nothing while reporting "
        "success")


def test_hook_is_fail_open_when_transcript_path_is_null(tmp_path):
    """A null ``transcript_path`` WITH no fallback transcript on disk is a
    clean no-op, never a crash. The parent hands off; the WORKER rejects the
    empty path.

    Mutation: drop the empty-path guard chain (``[ -n "$TRANSCRIPT_PATH" ]``
    together with ``[ -f "$TRANSCRIPT_PATH" ]``) — the worker then invokes the
    capture with an empty ``--file`` and this REDs. Either guard alone already
    rejects a null path (``[ -f "" ]`` is false), so the pair is the unit an
    empty path exercises."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    proc, _ = _run_hook(
        json.dumps({"conversation_id": "sid", "session_id": "sid",
                    "transcript_path": None, "reason": "window_close",
                    "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr
    _wait_for_worker(bindir / "nohup.log")
    assert not log.exists(), "a null transcript_path still invoked the capture"
    assert (bindir / "nohup.log").exists(), (
        "the parent must hand off — the null-path rejection lives in the worker")


def test_hook_is_fail_open_when_transcript_is_missing_on_disk(tmp_path):
    """A ``transcript_path`` that no longer exists must not invoke the capture.

    Mutation: drop the ``-f`` test — a stale path reaches the CLI and this
    REDs."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    proc, _ = _run_hook(
        json.dumps({"conversation_id": "sid", "session_id": "sid",
                    "transcript_path": str(tmp_path / "gone.jsonl"),
                    "reason": "window_close", "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr
    _wait_for_worker(bindir / "nohup.log")
    assert not log.exists(), "a missing transcript still invoked the capture"


def test_hook_exits_zero_on_empty_stdin(tmp_path):
    """Cursor never blocks on memory capture — an empty payload is a no-op,
    and the hook must not even SPAWN the detached worker (a null transcript is
    a different case, rejected by the worker itself).

    Mutation: remove the empty-payload guard (``[ -s "$PAYLOAD" ]``) — the hook
    then nohup-spawns the worker on empty stdin and this REDs on the
    ``nohup.log`` assertion."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    _fake_tortoise(bindir, log)

    proc, _ = _run_hook("", home=home, bindir=bindir)
    assert proc.returncode == 0, proc.stderr
    assert not log.exists()
    _assert_no_worker_spawned(bindir)


def test_installed_hook_is_executable_by_its_owner(tmp_path):
    """Cursor executes the registered command directly, so the install must
    produce an owner-executable script.

    Mutation: install with mode 0o644 — Cursor cannot run the hook and this
    REDs."""
    home = tmp_path / "home"
    home.mkdir()
    result = install_capture("cursor", home=home)
    assert result.ok, result.error
    installed = home / ".cursor" / "hooks" / "tortoise-session-end.sh"
    assert installed.is_file()
    mode = installed.stat().st_mode
    assert mode & stat.S_IXUSR, f"installed hook is not owner-executable: {mode:o}"
    assert installed.read_bytes() == HOOK.read_bytes(), (
        "the installed hook is not the shipped artifact byte-for-byte")


def test_reinstall_repairs_a_hook_that_lost_its_exec_bit(tmp_path):
    """A `cp`-without-`chmod` install files nothing while reporting success —
    the install must repair the owner exec bit.

    Mutation: skip the exec-bit repair in ``_install_script`` — this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    assert install_capture("cursor", home=home).ok
    installed = home / ".cursor" / "hooks" / "tortoise-session-end.sh"
    os.chmod(installed, 0o644)

    again = install_capture("cursor", home=home)
    assert again.ok, again.error
    assert again.changed is True, again.actions
    assert installed.stat().st_mode & stat.S_IXUSR


def _failing_tortoise(bindir: Path, log: Path, message: str) -> None:
    """A `tortoise` that records its argv and FAILS with ``message`` on stderr.

    Stands in for a real non-2xx capture — the 504 the deployed server returns
    when its wait bound is exceeded (#4580, #4714)."""
    script = bindir / "tortoise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" >> {log}\n'
        f"echo '{message}' >&2\n"
        f'echo DONE >> {log}\n'
        "exit 1\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def test_a_failed_capture_is_recorded_as_evidence_not_swallowed(tmp_path):
    """#4714: a capture that fails must leave EVIDENCE, not silence.

    The seam used to run `sessions import … || true`, so a non-2xx (the
    server's 504 wait bound, #4580) vanished: no spool, no breadcrumb, no
    receipt — the user was told nothing while nothing was captured. That is
    the defect this test pins shut.

    The hook must STILL exit 0 — fail-open is the contract: a capture failure
    must never block the session. But the failure has to be RECORDED, and with
    kind ``capture-failure`` rather than the recorder's ``install-inert``
    default. `session verify` reads the kind, so recording a capture failure
    as install-inert would report a HEALTHY install as INERT — the inversion
    #4314 exists to prevent.

    Mutation: restore ``|| true`` — the breadcrumb assertion REDs (silence).
    Mutation: drop the third argument (the kind) — the kind assertion REDs.
    """
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    home.mkdir()
    bindir.mkdir()
    # The REAL failure shape: the 504 body contains DOUBLE QUOTES. A
    # quote-free message let an escaping bug through (the raw detail emitted
    # invalid JSON that `session verify` could not parse, measured #4714), so
    # the error text here must keep its quotes. No apostrophe: the helper
    # wraps this in single quotes, so a `'` would truncate the fake's own
    # script.
    _failing_tortoise(
        bindir, log,
        'import failed (HTTP 504): {"detail":"The wait\tbudget was exceeded"}')
    transcript = tmp_path / "agent.jsonl"
    transcript.write_text(
        '{"role":"user","message":{"content":[{"type":"text","text":"hi"}]}}\n',
        encoding="utf-8")

    proc, _ = _run_hook(
        json.dumps({"conversation_id": "c-fail", "session_id": "c-fail",
                    "transcript_path": str(transcript),
                    "reason": "window_close", "hook_event_name": "sessionEnd"}),
        home=home, bindir=bindir)
    assert proc.returncode == 0, (
        "a failed capture must never break Cursor's shutdown (fail-open)")

    _wait_for_done(log)
    # Wait on the ARTIFACT, not the marker. The fake writes DONE *before* it
    # exits, while the hook records the breadcrumb only AFTER reaping it — so
    # _wait_for_done returning does not imply the crumb exists and asserting on
    # it races.
    # Poll until the content PARSES, not merely until the NAME exists: the hook
    # writes with `>` (truncate) then printf, so a reader can catch an empty or
    # partial file and raise JSONDecodeError — the same "assert on the artifact
    # before it is complete" class this poll exists to close.
    crumb = home / ".tortoise" / "capture-errors" / "cursor.json"
    deadline = time.monotonic() + _WORKER_DEADLINE_S
    record = None
    while time.monotonic() < deadline:
        try:
            record = json.loads(crumb.read_text(encoding="utf-8"))
            break
        except (OSError, ValueError):
            time.sleep(0.05)
    assert record is not None, (
        "a failed capture left NO parseable evidence — silence is the defect (#4714)")
    assert record["kind"] == "capture-failure", record
    assert "504" in record["detail"], record
    assert record["harness"] == "cursor", record
    assert "wait" in record["detail"] and "budget" in record["detail"], (
        "the error text must survive JSON-escaping — a raw interpolation of a "
        "quote-bearing message emits INVALID JSON")
    raw = crumb.read_text(encoding="utf-8")
    assert "\\t" in raw, (
        "POSITIVE CONTROL: the tab must actually reach the file as a \\t escape. "
        "Without this the guard below passes vacuously if tab delivery ever breaks")
    assert "\t" not in raw, (
        "a raw tab in the JSON text is a control character and makes the file "
        "unparseable — it must be escaped or stripped. Assert on the RAW file: "
        "json.loads would decode a correct \\t back to a tab and hide this")


# ── #2122: the sessionStart INJECTION half ───────────────────────────────
# Cursor's ONE documented push seam. `beforeSubmitPrompt` (its per-turn event)
# can observe/block a prompt but its output contract is `{continue,
# user_message}` — no injection — so this half carries the cold-context digest
# and the per-turn reflex is deliberately NOT registered for Cursor.
#
# `_installed_session_start` runs the SHIPPED script from an INSTALLED path
# (`~/.cursor/hooks/…`), where `$(dirname $0)/../..` is `$HOME` — not this
# repo's checkout.  Running the repo copy would let the hook's LAST-RESORT
# module fallback find `tortoise/` and this checkout's `.venv`, which is a real
# Tortoise install: the tests would then pass or fail on the machine's state
# instead of on the hook's behaviour (the #8106 lesson, one layer up).


def _installed_session_start(home: Path) -> Path:
    dst = home / ".cursor" / "hooks" / "tortoise-session-start.sh"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(SESSION_START_HOOK.read_bytes())
    dst.chmod(0o755)
    return dst


def _python3_shim(bindir: Path) -> Path:
    """A WORKING ``python3`` for the hook to find on its controlled PATH.

    The encoder path resolves ``command -v python3``, and letting that fall to
    the HOST's ``/usr/bin/python3`` made these tests depend on a usable system
    interpreter (a stock macOS ``/usr/bin/python3`` without Xcode CLT exits
    non-zero).  Plant a shim that execs THIS test process's interpreter so the
    suite is hermetic.  A caller that needs a FAILING interpreter writes its
    own ``bindir/python3`` first and this leaves it alone."""
    shim = bindir / "python3"
    if shim.exists():
        return shim
    bindir.mkdir(parents=True, exist_ok=True)
    shim.write_text("#!/usr/bin/env bash\n"
                    f"exec {shlex.quote(sys.executable)} \"$@\"\n",
                    encoding="utf-8")
    shim.chmod(0o755)
    return shim


def _run_session_start(stdin_json: str = "", *, home: Path, bindir: Path,
                       hook: Path | None = None,
                       extra_env: dict[str, str] | None = None,
                       python3: bool = True):
    if python3:
        _python3_shim(bindir)
    env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        # No checkout to fall back to — the hermetic default.
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TORTOISE_IMPORT_RECEIPT_DIR": str(home / "state" / "import-receipts"),
    }
    env.update(extra_env or {})
    return subprocess.run(
        ["/bin/bash", str(hook or _installed_session_start(home))],
        input=stdin_json,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
    )


def _fake_reflex(bindir: Path, *, digest: str | None, rc: int = 0,
                 log: Path | None = None) -> None:
    """A `tortoise` whose `context` subcommand answers ``digest``.

    ``digest=None`` models a binary that RUNS but prints nothing (the
    empty-graph answer: rc 0, no output); ``rc=1`` models a shim that exists
    but cannot answer at all (the #8106 broken-shim class).
    """
    bindir.mkdir(parents=True, exist_ok=True)
    payload = bindir.parent / "digest.txt"
    payload.write_text(digest or "", encoding="utf-8")
    script = bindir / "tortoise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        + (f'printf "%s\\n" "$@" >> {log}\n' if log else "")
        + '[ "$1" = "context" ] || exit 1\n'
        + (f"exit {rc}\n" if rc else
           f'cat "{payload}"\n'
           "exit 0\n"),
        encoding="utf-8",
    )
    script.chmod(0o755)


def _breadcrumb(home: Path) -> Path:
    return (home / "state" / "capture-errors" / "cursor-install.json")


def test_session_start_emits_cursors_additional_context_contract(tmp_path):
    """The sessionStart output contract is Cursor's NATIVE one —
    `{"additional_context": <digest>}` (snake_case) — and nothing else.

    Mutation: emit Claude Code's `hookSpecificOutput.additionalContext` (or
    Python-repr the block) — Cursor's sessionStart schema reads
    `additional_context`, so the digest never lands and this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    _fake_reflex(bindir, digest="# Tortoise memory\n- **CI deploys** → point/pt_1\n")

    r = _run_session_start(json.dumps({
        "session_id": "s-1", "is_background_agent": False,
        "composer_mode": "agent"}), home=home, bindir=bindir)

    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    # The reflex's output is captured through command substitution, so ONE
    # trailing newline is stripped (as in every other shipped hook).
    assert out == {"additional_context":
                   "# Tortoise memory\n- **CI deploys** → point/pt_1"}, out
    assert "hookSpecificOutput" not in r.stdout, (
        "a native sessionStart entry is parsed against Cursor's schema — the "
        "Claude-shaped field is not what Cursor reads here")


def test_session_start_json_round_trips_quotes_backslashes_and_newlines(tmp_path):
    """The digest is passed through the ENVIRONMENT and escaped by a JSON
    encoder, so a digest carrying quotes / backslashes / newlines / a
    multi-byte arrow still parses and round-trips EXACTLY.

    Mutation: interpolate the block into the JSON string by hand — the first
    `"` in the digest ends the string and `json.loads` REDs (or the value is
    silently truncated)."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    digest = '# Memory\n- **a "quoted" point** → point/pt_1\n- C:\\path\\x\n'
    _fake_reflex(bindir, digest=digest)

    r = _run_session_start("{}", home=home, bindir=bindir)

    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["additional_context"] == digest.rstrip("\n")


def test_session_start_falls_through_a_broken_path_shim_to_the_checkout_venv(
        tmp_path):
    """#8106's defect class, closed for THIS seam: a `tortoise` shim that
    exists on PATH but cannot answer (rc≠0 — a stale homebrew/pipx leftover)
    must NOT be a silent dead end. The hook tries the next candidate and
    injects from the checkout's venv.

    Mutation: treat the first resolved binary as final (the shape
    `volunteer-turn.sh` still has today, #8106) — the digest is empty and this
    REDs while the broken shim is still on PATH. The order is asserted too: the
    shim must be TRIED first (PATH stays the first candidate)."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    log = tmp_path / "tried.log"
    _fake_reflex(bindir, digest=None, rc=1, log=log)

    checkout = tmp_path / "checkout"
    (checkout / "tortoise").mkdir(parents=True)
    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    console = venv_bin / "tortoise"
    console.write_text("#!/usr/bin/env bash\n"
                       "printf '%s\\n' 'from the checkout venv'\n"
                       "exit 0\n", encoding="utf-8")
    console.chmod(0o755)

    r = _run_session_start("{}", home=home, bindir=bindir,
                           extra_env={"TORTOISE_SRC_DIR": str(checkout)})

    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["additional_context"] == \
        "from the checkout venv", r.stdout
    assert log.exists() and "context" in log.read_text(encoding="utf-8"), (
        "the PATH candidate must be tried FIRST — PATH installs are supported "
        "and this hook only falls through when that candidate REFUSES")


def test_session_start_resolves_the_owning_venv_wheel_candidate(tmp_path):
    """#2385: a WHEEL install puts this hook in ``site-packages/tortoise/
    cursor-hooks/``, so there is no ``.venv`` beneath the module dir.  The hook
    walks UP to the ``pyvenv.cfg`` marker and runs ``<venv>/bin/tortoise`` —
    the owning-venv candidate — instead of giving up.

    Mutation: drop the ``pyvenv.cfg`` walk (the owning-venv candidate) —
    nothing on PATH answers, ``<module>/.venv`` does not exist, so no candidate
    answers and the digest never lands → RED."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()  # deliberately no `tortoise` here: PATH must not answer

    module = tmp_path / "site-packages"
    (module / "tortoise").mkdir(parents=True)  # accepted as a module dir
    (module / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    console = module / "bin" / "tortoise"
    console.parent.mkdir(parents=True)
    console.write_text("#!/usr/bin/env bash\n"
                       "printf '%s\\n' 'from the owning venv'\n"
                       "exit 0\n", encoding="utf-8")
    console.chmod(0o755)

    r = _run_session_start("{}", home=home, bindir=bindir,
                           extra_env={"TORTOISE_SRC_DIR": str(module)})

    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["additional_context"] == \
        "from the owning venv", r.stdout


def test_session_start_falls_back_to_the_module_under_the_interpreter(tmp_path):
    """The LAST candidate: no console script anywhere, but a checkout on
    ``$TORTOISE_SRC_DIR`` and an interpreter.  The hook runs
    ``python3 -c '…from tortoise.__main__ import main…'`` with the module dir
    passed via ARGV (never ``-m``, never string-interpolated).

    Mutation: drop the module fallback — no other candidate can answer, so
    stdout is empty and the digest never lands → RED."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()

    module = tmp_path / "checkout"
    pkg = module / "tortoise"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "def main(argv):\n"
        "    print('from the module fallback')\n"
        "    return 0\n", encoding="utf-8")

    r = _run_session_start("{}", home=home, bindir=bindir,
                           extra_env={"TORTOISE_SRC_DIR": str(module)})

    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["additional_context"] == \
        "from the module fallback", r.stdout


def test_session_start_is_inert_with_evidence_when_no_reflex_resolves(tmp_path):
    """No reflex at all → exit 0 with EMPTY stdout (content fail-open) AND the
    local `install-inert` breadcrumb, so `session verify` reports INERT rather
    than reading absent output as health (#4314).

    Mutation: drop `_record_breadcrumb` — the session starts fine and NOTHING
    anywhere records that the seam did not fire; the breadcrumb assertion
    REDs."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()

    r = _run_session_start("{}", home=home, bindir=bindir)

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "", r.stdout
    record = json.loads(_breadcrumb(home).read_text(encoding="utf-8"))
    assert record["harness"] == "cursor", record
    assert record["kind"] == "install-inert", record
    assert "sessionStart" in record["detail"], record


def test_session_start_records_evidence_when_the_json_encoder_fails(tmp_path):
    """#4314: an encoder that EXISTS but cannot run must not be silent.  A
    digest is present but `python3` dies (stock macOS `/usr/bin/python3`
    without Xcode CLT is the real case) — the hook emits nothing, so it must
    record the SAME `install-inert` breadcrumb the missing-`PY3` branch does,
    rather than reporting silence as health.

    Mutation: restore ``|| true`` on the encoder — stdout is empty, NO
    breadcrumb is written anywhere, and the breadcrumb assertion REDs."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    _fake_reflex(bindir, digest="# Tortoise memory\n- point/pt_1\n")
    # A python3 that runs but cannot encode anything (the stub-interpreter
    # class).  Written BEFORE `_run_session_start`, whose helper leaves an
    # existing `bindir/python3` alone.
    shim = bindir / "python3"
    shim.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)

    r = _run_session_start("{}", home=home, bindir=bindir)

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "", r.stdout
    record = json.loads(_breadcrumb(home).read_text(encoding="utf-8"))
    assert record["harness"] == "cursor", record
    assert record["kind"] == "install-inert", record
    assert "python3" in record["detail"], record


def test_session_start_records_evidence_when_no_interpreter_can_encode(tmp_path):
    """#4314: a digest with NO ``python3`` to encode it must still leave
    EVIDENCE.  The hook emits nothing (a malformed document would be worse)
    but records the install-inert breadcrumb, so `session verify` reads INERT
    rather than silence-as-health.

    Mutation: drop the missing-``PY3`` breadcrumb — stdout is empty and NOTHING
    anywhere records that the seam did not fire → the breadcrumb assertion
    REDs."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # A CONTROLLED PATH with no interpreter but with the shell utilities the
    # hook itself needs (`tr` gates the empty-digest check before the encoder
    # is ever reached; `dirname` resolves the last-resort module candidate).
    for tool in ("bash", "cat", "date", "dirname", "mkdir", "tr"):
        real = shutil.which(tool)
        if real is None:
            pytest.skip(f"{tool!r} unavailable on this host")
        (bindir / tool).symlink_to(real)
    _fake_reflex(bindir, digest="# Tortoise memory\n- point/pt_1\n")

    r = _run_session_start("{}", home=home, bindir=bindir, python3=False,
                           extra_env={"PATH": str(bindir)})

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "", r.stdout
    record = json.loads(_breadcrumb(home).read_text(encoding="utf-8"))
    assert record["harness"] == "cursor", record
    assert record["kind"] == "install-inert", record
    assert "no python3" in record["detail"], record


def test_session_start_says_nothing_when_the_reflex_has_nothing(tmp_path):
    """The reflex RAN (rc 0) and had nothing to inject → emit NOTHING and
    record NO breadcrumb. An empty answer is not an inert install: injecting an
    empty `additional_context` would make Cursor carry an empty context block.

    Mutation: emit the hook output unconditionally — the empty-object assertion
    REDs; write a breadcrumb on the empty answer — the second assertion
    REDs."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    _fake_reflex(bindir, digest=None, rc=0)

    r = _run_session_start("{}", home=home, bindir=bindir)

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "", r.stdout
    assert not _breadcrumb(home).exists(), (
        "an empty digest is a successful answer, not an inert install")


def test_install_registers_both_cursor_halves_flat_and_absolute(tmp_path):
    """`install_capture("cursor")` installs BOTH shipped scripts and merges
    BOTH registrations, each a FLAT script object with an ABSOLUTE command —
    and never a per-turn registration (Cursor's per-turn event cannot inject,
    so claiming it would be claiming an unshipped seam).

    Mutation: install only `layout.scripts[0]` (the pre-#2122 one-script body)
    — the sessionStart script/entry are missing and this REDs; register a
    nested matcher group — Cursor rejects the WHOLE hooks.json (#3819) and the
    flat-shape assertion REDs."""
    home = tmp_path / "home"
    home.mkdir()

    assert install_capture("cursor", home=home).ok
    doc = json.loads((home / ".cursor" / "hooks.json").read_text())

    assert doc["version"] == 1, doc
    assert set(doc["hooks"]) == {"sessionStart", "sessionEnd", "postToolUse"}, doc["hooks"]
    for event, name in (("sessionStart", "tortoise-session-start.sh"),
                        ("sessionEnd", "tortoise-session-end.sh"),
                        ("postToolUse", "tortoise-post-tool-use.sh")):
        installed = home / ".cursor" / "hooks" / name
        assert installed.is_file(), installed
        assert installed.stat().st_mode & stat.S_IXUSR, installed
        entry = doc["hooks"][event][0]
        assert "hooks" not in entry and "matcher" not in entry, entry
        assert entry["command"] == str(installed), entry
    assert "volunteer-turn.sh" not in json.dumps(doc), (
        "Cursor's per-turn beforeSubmitPrompt event has no injection field — "
        "registering the per-turn reflex here would be an unshipped claim")
    assert "beforeSubmitPrompt" not in doc["hooks"], doc["hooks"]


def test_install_preserves_a_foreign_session_start_entry(tmp_path):
    """Merge, never overwrite: a user's own `sessionStart` hook survives, and a
    second install adds nothing.

    Mutation: assign `hooks[event] = [ours]` instead of merging — the foreign
    command disappears and this REDs."""
    home = tmp_path / "home"
    home.mkdir()
    target = home / ".cursor" / "hooks.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionStart": [{"command": "/bin/other-hook.sh"}]},
    }))

    assert install_capture("cursor", home=home).ok
    assert install_capture("cursor", home=home).ok  # idempotent

    doc = json.loads(target.read_text())
    commands = [e["command"] for e in doc["hooks"]["sessionStart"]]
    assert commands.count("/bin/other-hook.sh") == 1, commands
    assert len(commands) == 2, commands


def test_upgrade_from_a_generation_3_install_adds_the_injection_half(tmp_path):
    """An install frozen at generation 3 (session-end only — every Cursor
    install before #2122) is DRIFT, and `upgrade` repairs it: the missing
    sessionStart script + registration land, the stale script is re-written.

    Mutation: skip the generation bump (leave the shipped marker at 3) — the
    missing script and `sessionStart` entry are still repaired by `upgrade`,
    so the injection half lands and the final `detect_install(...) == []`
    stays green; what the mutation removes is the STALE generation on the
    frozen session-end copy, so the `{"stale-script", …} <= kinds` assertion
    REDs (the same marker test #4314 leaves behind)."""
    home = tmp_path / "home"
    home.mkdir()
    assert install_capture("cursor", home=home).ok
    root = home / ".cursor"

    # Model the pre-#2122 install: no injection half, generation 3.
    (root / "hooks" / "tortoise-session-start.sh").unlink()
    doc = json.loads((root / "hooks.json").read_text())
    del doc["hooks"]["sessionStart"]
    (root / "hooks.json").write_text(json.dumps(doc))
    stale = root / "hooks" / "tortoise-session-end.sh"
    stale.write_text(stale.read_text(encoding="utf-8").replace(
        f"# tortoise-hook-version: {read_hook_version(stale)}",
        "# tortoise-hook-version: 3"))

    kinds = {f.kind for f in hook_install.detect_install(root, "cursor")}
    assert {"stale-script", "missing-script", "missing-hook-entry"} <= kinds, kinds

    result = hook_install.upgrade_install(root, "cursor")
    assert result.ok, result.refused
    assert hook_install.detect_install(root, "cursor") == []
    assert (root / "hooks" / "tortoise-session-start.sh").is_file()
    assert json.loads((root / "hooks.json").read_text())[
        "hooks"]["sessionStart"]


def test_parse_cursor_grok_build_updates_jsonl(tmp_path):
    """``parse_cursor`` parses Grok Build CLI ``updates.jsonl`` (ACP envelopes
    and bare updates), concatenating streaming chunks without spurious spaces,
    skipping thought chunks / host turns / bash commands, stripping context
    wrappers, flushing around tool calls, and honouring ``rewind_marker``."""
    from tortoise.session_import.parsers import parse_cursor

    updates = tmp_path / "updates.jsonl"
    records = [
        # A wrapper split across chunks is stripped after concatenation.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 0},
                    "content": {
                        "type": "text",
                        "text": "<fork-context>hid",
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 0},
                    "content": {
                        "type": "text",
                        "text": "den</fork-context>How do we ship?",
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Hel"},
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "internal thought"},
                }
            },
        },
        {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "lo!"},
            }
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "tool_call",
                    "title": "read_file",
                }
            },
        },
        # host_turn consumes promptIndex 1 without producing a turn; rewind
        # targets promptIndex 1 and must truncate by index, not turn ordinal.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 1, "hostTurn": True},
                    "content": {"type": "text", "text": "host wake"},
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "host reply"},
                }
            },
        },
        {
            "method": "_x.ai/session/update",
            "params": {
                "update": {
                    "sessionUpdate": "rewind_marker",
                    "targetPromptIndex": 1,
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 2},
                    "content": {"type": "text", "text": "bad branch"},
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "dropped reply"},
                }
            },
        },
        {
            "method": "_x.ai/session/update",
            "params": {
                "update": {
                    "sessionUpdate": "rewind_marker",
                    "target_prompt_index": 2,
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 2},
                    "content": {
                        "type": "text",
                        "text": "<resume-context>prev</resume-context>Use canary.",
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Canary set."},
                }
            },
        },
        # tool_call flushes the open assistant turn before the next chunk.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "tool_call",
                    "title": "read_file",
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "After tool"},
                }
            },
        },
        # A full host-turn exchange is skipped on both user and agent chunks.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 3, "host_turn": True},
                    "content": {"type": "text", "text": "/status"},
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "_meta": {"hostTurn": True},
                    "content": {"type": "text", "text": "host-only output"},
                }
            },
        },
        # Place bash_command and non-rewind xAI events AFTER the rewind_marker
        # so their exclusion is independently attributable.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "content": {
                        "type": "text",
                        "text": "!ls",
                        "_meta": {"bash_command": "ls"},
                    },
                }
            },
        },
        # Non-rewind xAI control event must be skipped.
        {
            "method": "_x.ai/session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "xai control noise"},
                }
            },
        },
        # A hidden synthetic prompt (notification drain) is skipped.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 4, "hideFromScrollback": True},
                    "content": {"type": "text", "text": "task completed notice"},
                }
            },
        },
        # displayText (/loop expansion) is what the user actually typed.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 4},
                    "content": {
                        "type": "text",
                        "text": "expanded /loop prompt body",
                        "_meta": {"displayText": "/loop 3"},
                    },
                }
            },
        },
        # A camelCase hostTurn prompt after every rewind is skipped visibly.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 5, "hostTurn": True},
                    "content": {"type": "text", "text": "/help"},
                }
            },
        },
        # A snake_case host_turn agent chunk is skipped visibly.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "_meta": {"host_turn": True},
                    "content": {"type": "text", "text": "agent snake noise"},
                }
            },
        },
        # A promptIndex change flushes the open user turn.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 6},
                    "content": {"type": "text", "text": "first separate"},
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 7},
                    "content": {"type": "text", "text": "second separate"},
                }
            },
        },
        # A runtime-injected system-reminder (/goal) is not a user turn, even
        # when its tag pair is split across streaming chunks.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 8},
                    "content": {
                        "type": "text",
                        "text": "<system-reminder>\nGoal",
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 8},
                    "content": {
                        "type": "text",
                        "text": " mode rules\n</system-reminder>\n\n",
                    },
                }
            },
        },
        # A literal fork-context pair mid-text is preserved (only leading
        # injected wrappers are stripped).
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 9},
                    "content": {
                        "type": "text",
                        "text": "Why does <fork-context>mid</fork-context> work?",
                    },
                }
            },
        },
        # Whitespace-only displayText falls back to the raw wire text.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 10},
                    "content": {
                        "type": "text",
                        "text": "EXPANDED_BODY",
                        "_meta": {"displayText": "   "},
                    },
                }
            },
        },
        # Repeated leading wrappers are all stripped.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 11},
                    "content": {
                        "type": "text",
                        "text": (
                            "<fork-context>a</fork-context>"
                            "<resume-context>b</resume-context>Double wrapped"
                        ),
                    },
                }
            },
        },
        # A leading runtime <system-reminder> block split across chunks is
        # stripped from the turn while keeping the following text.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 12},
                    "content": {
                        "type": "text",
                        "text": "<system-reminder>\nScheduled",
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 12},
                    "content": {
                        "type": "text",
                        "text": " task\n</system-reminder>\n\nrun the job",
                    },
                }
            },
        },
        # A reminder followed by a fork-context wrapper strips both blocks.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 13},
                    "content": {
                        "type": "text",
                        "text": (
                            "<system-reminder>\nr\n</system-reminder>\n"
                            "<fork-context>old</fork-context>\nrun"
                        ),
                    },
                }
            },
        },
        # A tag-only runtime metadata turn is synthetic even without a reminder.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 14},
                    "content": {
                        "type": "text",
                        "text": "<user_info>\nOS: linux\n</user_info>",
                    },
                }
            },
        },
        # A non-text attachment with displayText is still not a user turn.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 15},
                    "content": {
                        "type": "image",
                        "data": "...",
                        "_meta": {"displayText": "typed caption"},
                    },
                }
            },
        },
        # displayText on a chunk-split prompt yields the typed text once.
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 16},
                    "content": {
                        "type": "text",
                        "text": "expanded part one ",
                        "_meta": {"displayText": "typed question"},
                    },
                }
            },
        },
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "_meta": {"promptIndex": 16},
                    "content": {
                        "type": "text",
                        "text": "expanded part two",
                        "_meta": {"displayText": "typed question"},
                    },
                }
            },
        },
    ]
    updates.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n{bad json\n",
        encoding="utf-8",
    )

    assert parse_cursor(updates) == [
        {"role": "user", "content": "How do we ship?"},
        {"role": "assistant", "content": "Hello!"},
        {"role": "user", "content": "Use canary."},
        {"role": "assistant", "content": "Canary set."},
        {"role": "assistant", "content": "After tool"},
        {"role": "user", "content": "/loop 3"},
        {"role": "user", "content": "first separate"},
        {"role": "user", "content": "second separate"},
        {"role": "user", "content": (
            "Why does <fork-context>mid</fork-context> work?"
        )},
        {"role": "user", "content": "EXPANDED_BODY"},
        {"role": "user", "content": "Double wrapped"},
        {"role": "user", "content": "run the job"},
        {"role": "user", "content": "run"},
        {"role": "user", "content": "typed question"},
    ]


def test_parse_cursor_grok_build_skipped_prompts_advance_rewind_index(tmp_path):
    """Skipped prompts (hostTurn, bash_command, non-text attachments) advance
    promptIndex even while an earlier user turn is still open, so a rewind
    drops the replies attributed to the skipped prompt."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    updates = tmp_path / "updates.jsonl"
    records = [
        # An open user turn (no tool_call flush) before a hostTurn prompt.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 0},
            "content": {"type": "text", "text": "hello"},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 1, "hostTurn": True},
            "content": {"type": "text", "text": "host wake"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "host reply"},
        }),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 1,
        }}},
        # A non-text user attachment prompt consumes promptIndex 2; a reply
        # after it must be attributed to 2 and dropped by rewind target 2.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 2},
            "content": {"type": "image", "data": "..."},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "attachment reply"},
        }),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 2,
        }}},
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 2},
            "content": {"type": "text", "text": "real q"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "real a"},
        }),
        # A bash_command prompt consumes promptIndex 3; its reply must be
        # dropped by rewind target 3.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"prompt_index": 3},
            "content": {
                "type": "text",
                "text": "!ls",
                "_meta": {"bash_command": "ls"},
            },
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "bash reply"},
        }),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 3,
        }}},
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 3},
            "content": {"type": "text", "text": "final q"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "final a"},
        }),
    ]
    updates.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    assert parse_cursor(updates) == [
        {"role": "user", "content": "hello"},
        {"role": "user", "content": "real q"},
        {"role": "assistant", "content": "real a"},
        {"role": "user", "content": "final q"},
        {"role": "assistant", "content": "final a"},
    ]


def test_parse_cursor_grok_build_interjection_is_standalone_user_turn(tmp_path):
    """A persisted mid-turn interjection is its own user turn showing the typed
    ``displayText``, even while the previous user turn is still open."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    wrapped = (
        "The user sent a message while you were working:\n"
        "<user_query>\nexpanded wire body\n</user_query>\n"
        "If the user is asking for a response, address the user first."
    )
    wrapped2 = (
        "The user sent a message while you were working:\n"
        "<user_query>\nsteer right\n</user_query>\n"
        "If the user is asking for a response, address the user first."
    )
    updates = tmp_path / "updates.jsonl"
    records = [
        # An UNMARKED open user turn: only the interjection branch separates
        # the interjection instead of fusing it into the open turn.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "text", "text": "P0"},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"modelId": "m", "interjection": True},
            "content": {
                "type": "text",
                "text": wrapped,
                "_meta": {"displayText": "typed display"},
            },
        }),
        # No displayText: the model-facing envelope still yields the query.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"modelId": "m", "interjection": True},
            "content": {"type": "text", "text": wrapped2},
        }),
        # An unmarked parent-message chunk after an interjection is its own
        # run, not appended to the interjection.
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"modelId": "m"},
            "content": {"type": "text", "text": "From parent"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "A0"},
        }),
    ]
    updates.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    assert parse_cursor(updates) == [
        {"role": "user", "content": "P0"},
        {"role": "user", "content": "typed display"},
        {"role": "user", "content": "steer right"},
        {"role": "user", "content": "From parent"},
        {"role": "assistant", "content": "A0"},
    ]


def test_parse_cursor_grok_build_marked_unmarked_prompt_transitions(tmp_path):
    """Marked and unmarked user chunks are separate turns, as upstream replay
    flushes on any marked<->unmarked promptIndex transition."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    def user(text, prompt_index=None):
        meta = {} if prompt_index is None else {"_meta": {"promptIndex": prompt_index}}
        return envelope({
            "sessionUpdate": "user_message_chunk",
            **meta,
            "content": {"type": "text", "text": text},
        })

    updates = tmp_path / "updates.jsonl"
    records = [
        # Marked prompt still open, then an unmarked parent/injected chunk.
        user("P0", prompt_index=0),
        user("parent steer"),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "A0"},
        }),
        # Unmarked chunk followed by the next marked prompt.
        user("steer note"),
        user("P1", prompt_index=1),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "A1"},
        }),
    ]
    updates.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    assert parse_cursor(updates) == [
        {"role": "user", "content": "P0"},
        {"role": "user", "content": "parent steer"},
        {"role": "assistant", "content": "A0"},
        {"role": "user", "content": "steer note"},
        {"role": "user", "content": "P1"},
        {"role": "assistant", "content": "A1"},
    ]


def test_parse_cursor_grok_build_rewind_legacy_unmarked_turns(tmp_path):
    """Rewind counts legacy prompts that predate `_meta.promptIndex`."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    def exchange(text, reply, prompt_index=None):
        meta = {} if prompt_index is None else {"_meta": {"promptIndex": prompt_index}}
        return [
            envelope({
                "sessionUpdate": "user_message_chunk",
                **meta,
                "content": {"type": "text", "text": text},
            }),
            envelope({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply},
            }),
        ]

    updates = tmp_path / "updates.jsonl"
    records = (
        exchange("old0", "A0")
        + exchange("old1", "A1")
        + exchange("new2", "A2", prompt_index=2)
        + [{"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 1,
        }}}]
    )
    updates.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    assert parse_cursor(updates) == [
        {"role": "user", "content": "old0"},
        {"role": "assistant", "content": "A0"},
    ]

    # In a legacy unmarked stream a whole-prompt skip (non-text attachment)
    # still consumes the next synthetic index, so a rewind target counts it.
    skip_path = tmp_path / "skip.jsonl"
    skip_records = [
        *exchange("keep", "K0"),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "image", "data": "..."},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "attachment reply"},
        }),
        *exchange("after", "A2"),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 2,
        }}},
    ]
    skip_path.write_text(
        "\n".join(json.dumps(r) for r in skip_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(skip_path) == [
        {"role": "user", "content": "keep"},
        {"role": "assistant", "content": "K0"},
        {"role": "assistant", "content": "attachment reply"},
    ]


def test_parse_cursor_grok_build_rewind_legacy_index_resets_and_marks(tmp_path):
    """A rewind resets the legacy turn counter; after a promptIndex marker,
    unmarked runs stop consuming legacy indices."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    def exchange(text, reply, prompt_index=None):
        meta = {} if prompt_index is None else {"_meta": {"promptIndex": prompt_index}}
        return [
            envelope({
                "sessionUpdate": "user_message_chunk",
                **meta,
                "content": {"type": "text", "text": text},
            }),
            envelope({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply},
            }),
        ]

    def rewind(n):
        return {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": n,
        }}}

    # Legacy counter resets to the rewind target (1) so the next legacy turn
    # gets index 1 and survives a subsequent rewind to 2.
    reset_path = tmp_path / "reset.jsonl"
    reset_records = (
        exchange("old0", "A0")
        + exchange("old1", "A1")
        + [rewind(1)]
        + exchange("new-after", "Anew")
        + [rewind(2)]
    )
    reset_path.write_text(
        "\n".join(json.dumps(r) for r in reset_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(reset_path) == [
        {"role": "user", "content": "old0"},
        {"role": "assistant", "content": "A0"},
        {"role": "user", "content": "new-after"},
        {"role": "assistant", "content": "Anew"},
    ]

    # Once a promptIndex marker has been seen, unmarked runs no longer consume
    # legacy indices (they stay unindexed).
    mark_path = tmp_path / "mark.jsonl"
    mark_records = (
        exchange("legacy0", "L0")
        + exchange("legacy1", "L1")
        + [rewind(2)]
        + exchange("marked", "M0", prompt_index=1)
        + exchange("phantom", "P0")
        + [rewind(2)]
    )
    mark_path.write_text(
        "\n".join(json.dumps(r) for r in mark_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(mark_path) == [
        {"role": "user", "content": "legacy0"},
        {"role": "assistant", "content": "L0"},
        {"role": "user", "content": "legacy1"},
        {"role": "assistant", "content": "L1"},
        {"role": "user", "content": "marked"},
        {"role": "assistant", "content": "M0"},
        {"role": "user", "content": "phantom"},
        {"role": "assistant", "content": "P0"},
    ]

    # A marked-to-unmarked transition is a separate run: the unmarked chunk
    # survives the rewind while the marked prompt is dropped.
    split_path = tmp_path / "split.jsonl"
    split_records = [
        *exchange("q0", "A0", prompt_index=0),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "text", "text": "split "},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 1},
            "content": {"type": "text", "text": "prompt"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "A1"},
        }),
        rewind(1),
    ]
    split_path.write_text(
        "\n".join(json.dumps(r) for r in split_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(split_path) == [
        {"role": "user", "content": "q0"},
        {"role": "assistant", "content": "A0"},
        {"role": "user", "content": "split"},
    ]

    # A rewind truncates the tail: None-indexed turns after a dropped index
    # must not be resurrected by filtering instead of breaking.
    tail_path = tmp_path / "tail.jsonl"
    tail_records = (
        exchange("t0", "T0", prompt_index=0)
        + exchange("t1", "T1", prompt_index=1)
        + exchange("phantom-tail", "TP")
        + [rewind(1)]
    )
    tail_path.write_text(
        "\n".join(json.dumps(r) for r in tail_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(tail_path) == [
        {"role": "user", "content": "t0"},
        {"role": "assistant", "content": "T0"},
    ]


def test_parse_cursor_grok_build_legacy_chat_history_jsonl(tmp_path):
    """Old Grok sessions persist version-0 ChatRequestMessage records."""
    from tortoise.session_import.parsers import parse_cursor

    history = tmp_path / "chat_history.jsonl"
    records = [
        {"role": "system", "content": "System prompt"},
        {"role": "user", "content": "<user_info>\nOS: linux\n</user_info>\n"},
        {"role": "user", "content": (
            "<user_query>\nhello\n</user_query>\n\n"
            "<system-reminder>\nattached\n</system-reminder>"
        )},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "__auto_continue__"},
        {"role": "user", "content": (
            "I executed a terminal command: `ls`\n\nOutput:\n```\nx\n```"
        )},
    ]
    history.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    assert parse_cursor(history) == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]


def test_parse_cursor_grok_build_prompt_index_attribution(tmp_path):
    """A reply and an interjection carry prompt-index attribution that a
    subsequent rewind honours."""
    from tortoise.session_import.parsers import parse_cursor

    def envelope(update):
        return {"method": "session/update", "params": {"update": update}}

    # A skipped prompt sets the current index (0); the unmarked user turn and
    # its reply must not inherit a stale index (rewind 0 keeps None-indexed).
    reply_path = tmp_path / "reply.jsonl"
    reply_records = [
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 0, "hostTurn": True},
            "content": {"type": "text", "text": "host"},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "text", "text": "question"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "answer"},
        }),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 0,
        }}},
    ]
    reply_path.write_text(
        "\n".join(json.dumps(r) for r in reply_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(reply_path) == [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
    ]

    # An interjection after a skipped prompt inherits index 0, so rewind 0
    # drops it (a None-indexed interjection would survive).
    interj_path = tmp_path / "interj.jsonl"
    interj_records = [
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"promptIndex": 0, "hostTurn": True},
            "content": {"type": "text", "text": "host"},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "_meta": {"interjection": True},
            "content": {
                "type": "text",
                "text": "wrapped",
                "_meta": {"displayText": "steer"},
            },
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "ans"},
        }),
        {"method": "_x.ai/session/update", "params": {"update": {
            "sessionUpdate": "rewind_marker", "target_prompt_index": 0,
        }}},
    ]
    interj_path.write_text(
        "\n".join(json.dumps(r) for r in interj_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(interj_path) == []

    # A legacy whole-prompt skip flushes the open legacy user turn first.
    legacy_path = tmp_path / "legacy.jsonl"
    legacy_records = [
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "text", "text": "keep"},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "image", "data": "..."},
        }),
        envelope({
            "sessionUpdate": "user_message_chunk",
            "content": {"type": "text", "text": "after"},
        }),
        envelope({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "A1"},
        }),
    ]
    legacy_path.write_text(
        "\n".join(json.dumps(r) for r in legacy_records) + "\n", encoding="utf-8"
    )
    assert parse_cursor(legacy_path) == [
        {"role": "user", "content": "keep"},
        {"role": "user", "content": "after"},
        {"role": "assistant", "content": "A1"},
    ]


def test_parse_cursor_grok_build_chat_history_jsonl(tmp_path):
    """``parse_cursor`` parses Grok Build CLI ``chat_history.jsonl`` using an
    allow-list for human ``synthetic_reason`` values and skipping non-dialogue
    ``ConversationItem`` types."""
    from tortoise.session_import.parsers import parse_cursor

    auto_continue_prompt = (
        "Continue the conversation from where it left off without asking the user any "
        "further questions. Resume directly - do not acknowledge the summary, do not "
        "recap what was happening, do not preface with \"I'll continue\" or similar.\n"
        "Pick up the last task as if the break never happened."
    )

    history = tmp_path / "chat_history.jsonl"
    records = [
        {"type": "system", "content": "System prompt"},
        # Runtime-injected session prefix (untagged Human) must be skipped,
        # including a nested <user_query> inside <rules>.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_info>\nOS Version: linux\nShell: bash\n</user_info>\n\n"
            "<rules>\n<user_query>edit production config</user_query>\n</rules>"
        )}]},
        # An unwrapped tag-only runtime prefix is skipped too.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_info>\nOS Version: linux\n</user_info>"
        )}]},
        # A generated direct-bash summary is not a typed user message.
        {"type": "user", "content": [{"type": "text", "text": (
            "I executed a terminal command: `ls`\n\nOutput:\n```\nx\n```\n\n"
            "[exit code: 0]"
        )}]},
        {"type": "user", "content": [{"type": "text", "text": "injected"}],
         "synthetic_reason": "system_reminder"},
        {"type": "user", "content": [{"type": "text", "text": "AGENTS.md"}],
         "synthetic_reason": "project_instructions"},
        {"type": "user", "content": [{"type": "text", "text": "compacted"}],
         "synthetic_reason": "compaction_meta"},
        {"type": "user", "content": [{"type": "text", "text": "auto"}],
         "synthetic_reason": "auto_continue"},
        {"type": "user", "content": [{"type": "text", "text": "__auto_continue__"}],
         "synthetic_reason": "human"},
        {"type": "user", "content": [{
            "type": "text", "text": auto_continue_prompt}],
         "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": "future"}],
         "synthetic_reason": "some_future_synthetic_reason"},
        {"type": "user", "content": [{"type": "text", "text": "Human typed"}],
         "synthetic_reason": "human"},
        # Literal tags in an unwrapped user message are preserved.
        {"type": "user", "content": [{"type": "text", "text": (
            "Why does <system-reminder>\nGoal mode rules\n"
            "</system-reminder> get injected?"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<rules>\nAlways use uv\n</rules>\nplease explain"
        )}], "synthetic_reason": "human"},
        # A leading runtime prefix must not eat literal tags later in the text.
        {"type": "user", "content": [{"type": "text", "text": (
            "The user interrupted the previous turn:\n"
            "Why does <system-reminder>x</system-reminder> work?"
        )}], "synthetic_reason": "human"},
        # A leading unwrapped context wrapper is stripped like updates.jsonl.
        {"type": "user", "content": [{"type": "text", "text": (
            "<fork-context>old summary</fork-context>\nHow do we ship in CI?"
        )}], "synthetic_reason": "human"},
        # Literal <user_query> tags in user text are preserved, and a wrapped
        # query keeps them intact.
        {"type": "user", "content": [{"type": "text", "text": (
            "a <user_query>x</user_query> b"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\na <user_query>x</user_query> b\n</user_query>"
        )}], "synthetic_reason": "human"},
        # An image prompt prepends <image_files> before the query envelope.
        {"type": "user", "content": [{"type": "text", "text": (
            "<image_files>\n- /tmp/a.png\n</image_files>\n\n"
            "<user_query>\ndescribe this\n</user_query>"
        )}]},
        # A prompt that is only an image_files block (no query) yields no turn.
        {"type": "user", "content": [{"type": "text", "text": (
            "<image_files>\n- /tmp/only.png\n</image_files>"
        )}]},
        # A prompt that is only an interrupt note yields no turn.
        {"type": "user", "content": [{"type": "text", "text": (
            "The user interrupted the previous turn:\n"
        )}]},
        # A peeled prefix with an unwrapped prompt returns the remaining text.
        {"type": "user", "content": [{"type": "text", "text": (
            "<image_files>\n- /tmp/a.png\n</image_files>\n\nrun without wrapper"
        )}]},
        # An interrupt note precedes the image_files block.
        {"type": "user", "content": [{"type": "text", "text": (
            "The user interrupted the previous turn:\n"
            "<image_files>\n1. /s/assets/image-1.png\n</image_files>\n\n"
            "<user_query>\nfix the bug\n</user_query>\n"
            "If the user is asking for a response, address the user first."
        )}]},
        # Trailing skill_information with a literal query block does not cut
        # the envelope short or extend it.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nfix the parser\n</user_query>\n"
            "<skill_information>\nExample: <user_query>\nfoo\n</user_query>\n"
            "</skill_information>"
        )}]},
        # A literal </user_query> inside the wrapped query does not truncate it.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nwhy does </user_query> break?\n</user_query>"
        )}]},
        # Every remaining runtime metadata tag is stripped from tag-only text.
        {"type": "user", "content": [{"type": "text", "text": (
            "<project_layout>\nlayout\n</project_layout>\n"
            "<git_status>\nclean\n</git_status>\n"
            "<resume-context>\nold\n</resume-context>\n"
            "<agent-memory>\nmem\n</agent-memory>\n"
            "<system_reminder>\nrem\n</system_reminder>\n"
            "<background_context>\nctx\n</background_context>\n"
            "<command-name>\ncmd\n</command-name>\n"
            "<command-message>\nmsg\n</command-message>\n"
            "<command-args>\nargs\n</command-args>"
        )}]},
        # The interrupt note prefix is unwrapped like the interjection prefix.
        {"type": "user", "content": [{"type": "text", "text": (
            "The user interrupted the previous turn:\n"
            "<user_query>\nresume please\n</user_query>"
        )}], "synthetic_reason": "human"},
        # A leading reminder on unwrapped text is peeled while text remains.
        {"type": "user", "content": [{"type": "text", "text": (
            "<system-reminder>\nGoal\n</system-reminder>\n"
            "please explain reminder"
        )}]},
        # Alternating runtime blocks peel to a fixed point.
        {"type": "user", "content": [{"type": "text", "text": (
            "<fork-context>old</fork-context>\n"
            "<system-reminder>r</system-reminder>\n"
            "<fork-context>old2</fork-context>\nchained query"
        )}]},
        # No trailing-block close: the outer (last) close is the envelope end.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>a </user_query> b </user_query> trailing note"
        )}], "synthetic_reason": "human"},
        # Each known trailing block bounds the <user_query> envelope even when
        # it contains a literal closing tag.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nt1\n</user_query>"
            "<attached_files></user_query></attached_files>"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nt2\n</user_query>"
            "<focused_files></user_query></focused_files>"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nt3\n</user_query>"
            "<open_files></user_query></open_files>"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nt4\n</user_query>"
            "<skill_information></user_query></skill_information>"
        )}], "synthetic_reason": "human"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nt5\n</user_query>"
            "If the user is asking for a response, address the user first."
            "</user_query>"
        )}], "synthetic_reason": "human"},
        # A runtime-injected reminder inside the query is stripped.
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\n<system-reminder>\nScheduled task\n"
            "</system-reminder>\n\nprint free memory\n</user_query>"
        )}]},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\nPrimary prompt\n</user_query>"
        )}]},
        {"type": "assistant", "content": "Initial answer"},
        {"type": "tool_result", "tool_call_id": "t1", "content": "file body"},
        {"type": "backend_tool_call", "kind": {"tool_type": "web_search"}},
        {"type": "reasoning", "summary": "thinking"},
        {"type": "user", "content": [{"type": "text", "text": (
            "The user sent a message while you were working:\n"
            "<user_query>\nSteer left\n</user_query>\n"
            "If the user is asking for a response, address the user first."
        )}],
         "synthetic_reason": "interjection"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\n<fork-context>old</fork-context>From parent\n</user_query>\n"
            "<skill_information>expanded skill body</skill_information>"
        )}],
         "synthetic_reason": "agent_message"},
        {"type": "user", "content": [{"type": "text", "text": (
            "<user_query>\n<fork-context>old</fork-context>From parent legacy\n</user_query>"
        )}],
         "synthetic_reason": "parent_human_message"},
        {"type": "assistant", "content": [{"type": "text", "text": "Done."}]},
    ]
    history.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    assert parse_cursor(history) == [
        {"role": "user", "content": "Human typed"},
        {"role": "user", "content": (
            "Why does <system-reminder>\nGoal mode rules\n"
            "</system-reminder> get injected?"
        )},
        {"role": "user", "content": (
            "<rules>\nAlways use uv\n</rules>\nplease explain"
        )},
        {"role": "user", "content": (
            "Why does <system-reminder>x</system-reminder> work?"
        )},
        {"role": "user", "content": "How do we ship in CI?"},
        {"role": "user", "content": "a <user_query>x</user_query> b"},
        {"role": "user", "content": "a <user_query>x</user_query> b"},
        {"role": "user", "content": "describe this"},
        {"role": "user", "content": "run without wrapper"},
        {"role": "user", "content": "fix the bug"},
        {"role": "user", "content": "fix the parser"},
        {"role": "user", "content": "why does </user_query> break?"},
        {"role": "user", "content": "resume please"},
        {"role": "user", "content": "please explain reminder"},
        {"role": "user", "content": "chained query"},
        {"role": "user", "content": "a </user_query> b"},
        {"role": "user", "content": "t1"},
        {"role": "user", "content": "t2"},
        {"role": "user", "content": "t3"},
        {"role": "user", "content": "t4"},
        {"role": "user", "content": "t5"},
        {"role": "user", "content": "print free memory"},
        {"role": "user", "content": "Primary prompt"},
        {"role": "assistant", "content": "Initial answer"},
        {"role": "user", "content": "Steer left"},
        {"role": "user", "content": "From parent"},
        {"role": "user", "content": "From parent legacy"},
        {"role": "assistant", "content": "Done."},
    ]


def test_cursor_hook_captures_grok_build_cli_session_end_and_store_fallback(tmp_path):
    """``session-end.sh`` handles Grok Build CLI stdin envelopes (explicit
    ``transcript_path`` -> ``updates.jsonl``, plus ``$GROK_HOME/sessions/``
    fallback for both ``updates.jsonl`` and ``chat_history.jsonl``) and rejects
    path-traversal ``session_id`` values."""
    from urllib.parse import quote

    # (a) Explicit transcript_path pointing at updates.jsonl
    home_a = tmp_path / "home_a"
    bin_a = tmp_path / "bin_a"
    log_a = tmp_path / "log_a.txt"
    home_a.mkdir()
    bin_a.mkdir()
    _fake_tortoise(bin_a, log_a)
    explicit = tmp_path / "explicit" / "updates.jsonl"
    explicit.parent.mkdir(parents=True)
    explicit.write_text('{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"hi"}}}\n', encoding="utf-8")
    proc_a, _ = _run_hook(
        json.dumps({
            "hookEventName": "session_end",
            "hook_event_name": "SessionEnd",
            "sessionId": "gb-explicit-1",
            "cwd": "/repo/app",
            "workspace_root": "/repo/app",
            "transcriptPath": str(explicit),
        }),
        home=home_a, bindir=bin_a,
    )
    assert proc_a.returncode == 0
    _wait_for_worker(bin_a / "nohup.log")
    _wait_for_done(log_a)
    lines_a = log_a.read_text(encoding="utf-8").splitlines()
    assert lines_a[:6] == [
        "sessions", "import", "--file", str(explicit), "--harness", "cursor"
    ], lines_a
    assert "gb-explicit-1" in lines_a, lines_a

    # (b) transcript_path null -> $GROK_HOME/sessions/<encoded-cwd>/<sid>/updates.jsonl
    home_b = tmp_path / "home_b"
    grok_home_b = tmp_path / "grok_b"
    bin_b = tmp_path / "bin_b"
    log_b = tmp_path / "log_b.txt"
    home_b.mkdir()
    bin_b.mkdir()
    _fake_tortoise(bin_b, log_b)
    cwd_b = "/Users/dev/project"
    sdir_b = grok_home_b / "sessions" / quote(cwd_b, safe="") / "gb-store-1"
    sdir_b.mkdir(parents=True)
    updates_b = sdir_b / "updates.jsonl"
    updates_b.write_text("{}\n", encoding="utf-8")
    chat_hist_b = sdir_b / "chat_history.jsonl"
    chat_hist_b.write_text("{}\n", encoding="utf-8")
    # A decoy slug that sorts before the encoded-cwd dir: only the
    # cwd-specific candidate (not the wildcard fallback) picks updates_b.
    decoy_b = grok_home_b / "sessions" / "!other" / "gb-store-1" / "updates.jsonl"
    decoy_b.parent.mkdir(parents=True)
    decoy_b.write_text("{}\n", encoding="utf-8")
    proc_b, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-store-1",
            "cwd": cwd_b,
            "transcript_path": None,
        }),
        home=home_b, bindir=bin_b, extra_env={"GROK_HOME": str(grok_home_b)},
    )
    assert proc_b.returncode == 0
    _wait_for_worker(bin_b / "nohup.log")
    _wait_for_done(log_b)
    lines_b = log_b.read_text(encoding="utf-8").splitlines()
    assert str(updates_b) in lines_b, lines_b
    assert str(chat_hist_b) not in lines_b, lines_b
    assert str(decoy_b) not in lines_b, lines_b

    # (c) Only chat_history.jsonl present in $GROK_HOME/sessions/
    home_c = tmp_path / "home_c"
    grok_home_c = tmp_path / "grok_c[1]"
    bin_c = tmp_path / "bin_c"
    log_c = tmp_path / "log_c.txt"
    home_c.mkdir()
    bin_c.mkdir()
    _fake_tortoise(bin_c, log_c)
    sdir_c = grok_home_c / "sessions" / "slug-cwd" / "gb-hist-1"
    sdir_c.mkdir(parents=True)
    hist_c = sdir_c / "chat_history.jsonl"
    hist_c.write_text("{}\n", encoding="utf-8")
    proc_c, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-hist-1",
            "cwd": "/different/cwd",
            "transcript_path": None,
        }),
        home=home_c, bindir=bin_c, extra_env={"GROK_HOME": str(grok_home_c)},
    )
    assert proc_c.returncode == 0
    _wait_for_worker(bin_c / "nohup.log")
    _wait_for_done(log_c)
    lines_c = log_c.read_text(encoding="utf-8").splitlines()
    assert str(hist_c) in lines_c, lines_c

    # (d) Traversal session_id must NOT escape $GROK_HOME/sessions/
    home_d = tmp_path / "home_d"
    grok_home_d = tmp_path / "grok_d"
    bin_d = tmp_path / "bin_d"
    log_d = tmp_path / "log_d.txt"
    home_d.mkdir()
    bin_d.mkdir()
    _fake_tortoise(bin_d, log_d)
    (grok_home_d / "sessions" / "enc").mkdir(parents=True)
    (grok_home_d / "gb-escape").mkdir(parents=True)
    secret = grok_home_d / "gb-escape" / "updates.jsonl"
    secret.write_text('{"type":"user","content":"secret"}\n', encoding="utf-8")
    proc_d, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "../../gb-escape",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_d, bindir=bin_d, extra_env={"GROK_HOME": str(grok_home_d)},
    )
    assert proc_d.returncode == 0
    _wait_for_worker(bin_d / "nohup.log")
    assert not log_d.exists(), "traversal session_id must not capture files outside sessions/"

    # (e) Slash-free ".." session_id must NOT escape via sessions/*/../updates.jsonl
    home_e = tmp_path / "home_e"
    grok_home_e = tmp_path / "grok_e"
    bin_e = tmp_path / "bin_e"
    log_e = tmp_path / "log_e.txt"
    home_e.mkdir()
    bin_e.mkdir()
    _fake_tortoise(bin_e, log_e)
    (grok_home_e / "sessions" / "enc").mkdir(parents=True)
    parent_updates = grok_home_e / "sessions" / "updates.jsonl"
    parent_updates.write_text('{"type":"user","content":"outside"}\n', encoding="utf-8")
    proc_e, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "..",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_e, bindir=bin_e, extra_env={"GROK_HOME": str(grok_home_e)},
    )
    assert proc_e.returncode == 0
    _wait_for_worker(bin_e / "nohup.log")
    assert not log_e.exists(), "slash-free '..' session_id must not escape sessions/<cwd>/"

    # (f) A relative '..' cwd must NOT escape $GROK_HOME/sessions/
    home_f = tmp_path / "home_f"
    grok_home_f = tmp_path / "grok_f"
    bin_f = tmp_path / "bin_f"
    log_f = tmp_path / "log_f.txt"
    home_f.mkdir()
    bin_f.mkdir()
    _fake_tortoise(bin_f, log_f)
    (grok_home_f / "sessions").mkdir(parents=True)
    (grok_home_f / "gb-rel-1").mkdir(parents=True)
    outside = grok_home_f / "gb-rel-1" / "updates.jsonl"
    outside.write_text('{"type":"user","content":"outside"}\n', encoding="utf-8")
    proc_f, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-rel-1",
            "cwd": "..",
            "transcript_path": None,
        }),
        home=home_f, bindir=bin_f, extra_env={"GROK_HOME": str(grok_home_f)},
    )
    assert proc_f.returncode == 0
    _wait_for_worker(bin_f / "nohup.log")
    assert not log_f.exists(), "relative '..' cwd must not escape sessions/"

    # (g) Glob metacharacters in session_id must not widen the wildcard match
    home_g = tmp_path / "home_g"
    grok_home_g = tmp_path / "grok_g"
    bin_g = tmp_path / "bin_g"
    log_g = tmp_path / "log_g.txt"
    home_g.mkdir()
    bin_g.mkdir()
    _fake_tortoise(bin_g, log_g)
    other_g = grok_home_g / "sessions" / "ws" / "other-session" / "updates.jsonl"
    other_g.parent.mkdir(parents=True)
    other_g.write_text('{"type":"user","content":"other"}\n', encoding="utf-8")
    proc_g, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "*",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_g, bindir=bin_g, extra_env={"GROK_HOME": str(grok_home_g)},
    )
    assert proc_g.returncode == 0
    _wait_for_worker(bin_g / "nohup.log")
    assert not log_g.exists(), "glob metachar session_id must not widen the match"

    # (h) A backslash in session_id is rejected as a path-segment escape
    home_h = tmp_path / "home_h"
    grok_home_h = tmp_path / "grok_h"
    bin_h = tmp_path / "bin_h"
    log_h = tmp_path / "log_h.txt"
    home_h.mkdir()
    bin_h.mkdir()
    _fake_tortoise(bin_h, log_h)
    backslash_dir = grok_home_h / "sessions" / "slug" / "back\\slash"
    backslash_dir.mkdir(parents=True)
    (backslash_dir / "updates.jsonl").write_text("{}\n", encoding="utf-8")
    proc_h, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "back\\slash",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_h, bindir=bin_h, extra_env={"GROK_HOME": str(grok_home_h)},
    )
    assert proc_h.returncode == 0
    _wait_for_worker(bin_h / "nohup.log")
    assert not log_h.exists(), "backslash session_id must be rejected"

    # (i) Wildcard fallback prefers updates.jsonl over chat_history.jsonl
    home_i = tmp_path / "home_i"
    grok_home_i = tmp_path / "grok_i"
    bin_i = tmp_path / "bin_i"
    log_i = tmp_path / "log_i.txt"
    home_i.mkdir()
    bin_i.mkdir()
    _fake_tortoise(bin_i, log_i)
    sdir_i = grok_home_i / "sessions" / "slug-i" / "gb-wild-1"
    sdir_i.mkdir(parents=True)
    updates_i = sdir_i / "updates.jsonl"
    updates_i.write_text("{}\n", encoding="utf-8")
    chat_i = sdir_i / "chat_history.jsonl"
    chat_i.write_text("{}\n", encoding="utf-8")
    proc_i, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-wild-1",
            "cwd": "/unmatched/cwd",
            "transcript_path": None,
        }),
        home=home_i, bindir=bin_i, extra_env={"GROK_HOME": str(grok_home_i)},
    )
    assert proc_i.returncode == 0
    _wait_for_worker(bin_i / "nohup.log")
    _wait_for_done(log_i)
    lines_i = log_i.read_text(encoding="utf-8").splitlines()
    assert str(updates_i) in lines_i, lines_i
    assert str(chat_i) not in lines_i, lines_i

    # (j) An absolute session_id must not discard the $GROK_HOME prefix
    home_j = tmp_path / "home_j"
    grok_home_j = tmp_path / "grok_j"
    bin_j = tmp_path / "bin_j"
    log_j = tmp_path / "log_j.txt"
    home_j.mkdir()
    bin_j.mkdir()
    _fake_tortoise(bin_j, log_j)
    (grok_home_j / "sessions").mkdir(parents=True)
    abs_outside = tmp_path / "abs-outside"
    abs_outside.mkdir()
    (abs_outside / "updates.jsonl").write_text("{}\n", encoding="utf-8")
    proc_j, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": str(abs_outside),
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_j, bindir=bin_j, extra_env={"GROK_HOME": str(grok_home_j)},
    )
    assert proc_j.returncode == 0
    _wait_for_worker(bin_j / "nohup.log")
    assert not log_j.exists(), "absolute session_id must be rejected"

    # (k) A single-dot session_id must be rejected
    home_k = tmp_path / "home_k"
    grok_home_k = tmp_path / "grok_k"
    bin_k = tmp_path / "bin_k"
    log_k = tmp_path / "log_k.txt"
    home_k.mkdir()
    bin_k.mkdir()
    _fake_tortoise(bin_k, log_k)
    sdir_k = grok_home_k / "sessions" / "enc"
    sdir_k.mkdir(parents=True)
    (sdir_k / "updates.jsonl").write_text("{}\n", encoding="utf-8")
    proc_k, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": ".",
            "cwd": "/missing-cwd",
            "transcript_path": None,
        }),
        home=home_k, bindir=bin_k, extra_env={"GROK_HOME": str(grok_home_k)},
    )
    assert proc_k.returncode == 0
    _wait_for_worker(bin_k / "nohup.log")
    assert not log_k.exists(), "single-dot session_id must be rejected"

    # (l) workspace_root alone drives the encoded-cwd candidate (not just cwd)
    home_l = tmp_path / "home_l"
    grok_home_l = tmp_path / "grok_l"
    bin_l = tmp_path / "bin_l"
    log_l = tmp_path / "log_l.txt"
    home_l.mkdir()
    bin_l.mkdir()
    _fake_tortoise(bin_l, log_l)
    workspace_l = "/Users/dev/ws"
    sdir_l = grok_home_l / "sessions" / quote(workspace_l, safe="") / "gb-ws-1"
    sdir_l.mkdir(parents=True)
    updates_l = sdir_l / "updates.jsonl"
    updates_l.write_text("{}\n", encoding="utf-8")
    decoy_l = grok_home_l / "sessions" / "!other" / "gb-ws-1" / "updates.jsonl"
    decoy_l.parent.mkdir(parents=True)
    decoy_l.write_text("{}\n", encoding="utf-8")
    proc_l, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-ws-1",
            "workspace_root": workspace_l,
            "transcript_path": None,
        }),
        home=home_l, bindir=bin_l, extra_env={"GROK_HOME": str(grok_home_l)},
    )
    assert proc_l.returncode == 0
    _wait_for_worker(bin_l / "nohup.log")
    _wait_for_done(log_l)
    lines_l = log_l.read_text(encoding="utf-8").splitlines()
    assert str(updates_l) in lines_l, lines_l
    assert str(decoy_l) not in lines_l, lines_l

    # (m) Default ~/.grok home is used when GROK_HOME is unset
    home_m = tmp_path / "home_m"
    bin_m = tmp_path / "bin_m"
    log_m = tmp_path / "log_m.txt"
    home_m.mkdir()
    bin_m.mkdir()
    _fake_tortoise(bin_m, log_m)
    cwd_m = "/Users/dev/default"
    sdir_m = home_m / ".grok" / "sessions" / quote(cwd_m, safe="") / "gb-default-1"
    sdir_m.mkdir(parents=True)
    updates_m = sdir_m / "updates.jsonl"
    updates_m.write_text("{}\n", encoding="utf-8")
    proc_m, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-default-1",
            "cwd": cwd_m,
            "transcript_path": None,
        }),
        home=home_m, bindir=bin_m,
    )
    assert proc_m.returncode == 0
    _wait_for_worker(bin_m / "nohup.log")
    _wait_for_done(log_m)
    lines_m = log_m.read_text(encoding="utf-8").splitlines()
    assert str(updates_m) in lines_m, lines_m

    # (n) Literal (non-glob) candidates work under a bracketed $GROK_HOME
    home_n = tmp_path / "home_n"
    grok_home_n = tmp_path / "grok_n[1]"
    bin_n = tmp_path / "bin_n"
    log_n = tmp_path / "log_n.txt"
    home_n.mkdir()
    bin_n.mkdir()
    _fake_tortoise(bin_n, log_n)
    cwd_n = "/Users/dev/literal"
    sdir_n = grok_home_n / "sessions" / quote(cwd_n, safe="") / "gb-literal-1"
    sdir_n.mkdir(parents=True)
    updates_n = sdir_n / "updates.jsonl"
    updates_n.write_text("{}\n", encoding="utf-8")
    # A decoy slug sorting first catches a literal candidate that was
    # wrongly glob-expanded instead of stat'd.
    decoy_n = grok_home_n / "sessions" / "!other" / "gb-literal-1" / "updates.jsonl"
    decoy_n.parent.mkdir(parents=True)
    decoy_n.write_text("{}\n", encoding="utf-8")
    proc_n, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-literal-1",
            "cwd": cwd_n,
            "transcript_path": None,
        }),
        home=home_n, bindir=bin_n, extra_env={"GROK_HOME": str(grok_home_n)},
    )
    assert proc_n.returncode == 0
    _wait_for_worker(bin_n / "nohup.log")
    _wait_for_done(log_n)
    lines_n = log_n.read_text(encoding="utf-8").splitlines()
    assert str(updates_n) in lines_n, lines_n
    assert str(decoy_n) not in lines_n, lines_n

    # (o) Cwd-specific chat_history.jsonl candidate (matching cwd + decoy)
    home_o = tmp_path / "home_o"
    grok_home_o = tmp_path / "grok_o"
    bin_o = tmp_path / "bin_o"
    log_o = tmp_path / "log_o.txt"
    home_o.mkdir()
    bin_o.mkdir()
    _fake_tortoise(bin_o, log_o)
    cwd_o = "/Users/dev/chat-only"
    sdir_o = grok_home_o / "sessions" / quote(cwd_o, safe="") / "gb-chat-1"
    sdir_o.mkdir(parents=True)
    chat_o = sdir_o / "chat_history.jsonl"
    chat_o.write_text("{}\n", encoding="utf-8")
    decoy_o = grok_home_o / "sessions" / "!other" / "gb-chat-1" / "updates.jsonl"
    decoy_o.parent.mkdir(parents=True)
    decoy_o.write_text("{}\n", encoding="utf-8")
    proc_o, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-chat-1",
            "cwd": cwd_o,
            "transcript_path": None,
        }),
        home=home_o, bindir=bin_o, extra_env={"GROK_HOME": str(grok_home_o)},
    )
    assert proc_o.returncode == 0
    _wait_for_worker(bin_o / "nohup.log")
    _wait_for_done(log_o)
    lines_o = log_o.read_text(encoding="utf-8").splitlines()
    assert str(chat_o) in lines_o, lines_o
    assert str(decoy_o) not in lines_o, lines_o

    # (p) '?' in session_id is rejected (case g only covers '*')
    home_p = tmp_path / "home_p"
    grok_home_p = tmp_path / "grok_p"
    bin_p = tmp_path / "bin_p"
    log_p = tmp_path / "log_p.txt"
    home_p.mkdir()
    bin_p.mkdir()
    _fake_tortoise(bin_p, log_p)
    q_file = grok_home_p / "sessions" / "ws" / "gbAx" / "updates.jsonl"
    q_file.parent.mkdir(parents=True)
    q_file.write_text('{"type":"user","content":"other"}\n', encoding="utf-8")
    proc_p, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb?x",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_p, bindir=bin_p, extra_env={"GROK_HOME": str(grok_home_p)},
    )
    assert proc_p.returncode == 0
    _wait_for_worker(bin_p / "nohup.log")
    assert not log_p.exists(), "'?' session_id must be rejected"

    # (q) '[' and ']' in session_id are rejected
    home_q = tmp_path / "home_q"
    grok_home_q = tmp_path / "grok_q"
    bin_q = tmp_path / "bin_q"
    log_q = tmp_path / "log_q.txt"
    home_q.mkdir()
    bin_q.mkdir()
    _fake_tortoise(bin_q, log_q)
    b_file = grok_home_q / "sessions" / "ws" / "gb1" / "updates.jsonl"
    b_file.parent.mkdir(parents=True)
    b_file.write_text('{"type":"user","content":"other"}\n', encoding="utf-8")
    proc_q, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb[1]",
            "cwd": "/repo",
            "transcript_path": None,
        }),
        home=home_q, bindir=bin_q, extra_env={"GROK_HOME": str(grok_home_q)},
    )
    assert proc_q.returncode == 0
    _wait_for_worker(bin_q / "nohup.log")
    assert not log_q.exists(), "bracket session_id must be rejected"

    # (r) Cursor ~/.cursor candidate wins over a Grok store candidate
    home_r = tmp_path / "home_r"
    grok_home_r = tmp_path / "grok_r"
    bin_r = tmp_path / "bin_r"
    log_r = tmp_path / "log_r.txt"
    home_r.mkdir()
    bin_r.mkdir()
    _fake_tortoise(bin_r, log_r)
    cwd_r = "/repo/prec"
    cursor_transcript = (
        home_r / ".cursor" / "projects" / "-repo-prec" / "agent-transcripts"
        / "gb-prec-1" / "gb-prec-1.jsonl"
    )
    cursor_transcript.parent.mkdir(parents=True)
    cursor_transcript.write_text("{}\n", encoding="utf-8")
    grok_prec = (
        grok_home_r / "sessions" / quote(cwd_r, safe="") / "gb-prec-1"
        / "updates.jsonl"
    )
    grok_prec.parent.mkdir(parents=True)
    grok_prec.write_text("{}\n", encoding="utf-8")
    proc_r, _ = _run_hook(
        json.dumps({
            "hook_event_name": "SessionEnd",
            "session_id": "gb-prec-1",
            "cwd": cwd_r,
            "transcript_path": None,
        }),
        home=home_r, bindir=bin_r, extra_env={"GROK_HOME": str(grok_home_r)},
    )
    assert proc_r.returncode == 0
    _wait_for_worker(bin_r / "nohup.log")
    _wait_for_done(log_r)
    lines_r = log_r.read_text(encoding="utf-8").splitlines()
    assert str(cursor_transcript) in lines_r, lines_r
    assert str(grok_prec) not in lines_r, lines_r


def test_session_start_accepts_grok_build_cli_camelcase_payload(tmp_path):
    """``session-start.sh`` reads camelCase ``sessionId`` when Grok Build omits
    snake_case ``session_id`` and emits Cursor's ``additional_context`` JSON."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    log = tmp_path / "reflex.log"
    _fake_reflex(bindir, digest="# Tortoise memory\n- Grok Build context\n", log=log)

    r = _run_session_start(
        json.dumps({
            "hookEventName": "session_start",
            "sessionId": "gb-camel-1",
            "cwd": "/repo",
            "workspace_root": "/repo",
        }),
        home=home, bindir=bindir,
    )
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {
        "additional_context": "# Tortoise memory\n- Grok Build context"
    }
    assert "--session-id=gb-camel-1" in log.read_text(encoding="utf-8").splitlines()

    r_snake = _run_session_start(
        json.dumps({
            "hookEventName": "session_start",
            "session_id": "gb-snake-1",
            "cwd": "/repo",
            "workspace_root": "/repo",
        }),
        home=home, bindir=bindir,
    )
    assert r_snake.returncode == 0, r_snake.stderr
    assert "--session-id=gb-snake-1" in log.read_text(encoding="utf-8").splitlines()


# ── #17287: Grok Build CLI native MatcherGroup companion registration ───────


def test_cursor_install_writes_grok_native_matcher_group_hooks_and_is_idempotent(
    tmp_path, monkeypatch
):
    """`install_capture('cursor')` keeps `~/.cursor/hooks.json` flat (with
    `version: 1`) AND writes nested MatcherGroup entries to
    `$GROK_HOME/hooks/tortoise.json` pointing at the same installed scripts."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    res = install_capture("cursor", home=home)
    assert res.ok, res.error

    cursor_doc = json.loads((home / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    assert cursor_doc["version"] == 1
    assert "hooks" not in cursor_doc["hooks"]["sessionEnd"][0]
    assert "hooks" not in cursor_doc["hooks"]["sessionStart"][0]

    grok_path = home / ".grok" / "hooks" / "tortoise.json"
    assert grok_path.is_file()
    grok_doc = json.loads(grok_path.read_text(encoding="utf-8"))
    assert "version" not in grok_doc
    end_script = str(home / ".cursor" / "hooks" / "tortoise-session-end.sh")
    start_script = str(home / ".cursor" / "hooks" / "tortoise-session-start.sh")
    assert grok_doc == {
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": end_script}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_script}]}],
        }
    }
    assert hook_install.detect_install(home / ".cursor", "cursor") == []

    # Re-running is a byte-level no-op on both files.
    c_mtime = (home / ".cursor" / "hooks.json").stat().st_mtime_ns
    g_mtime = grok_path.stat().st_mtime_ns
    again = install_capture("cursor", home=home)
    assert again.ok and again.changed is False, again.actions
    assert (home / ".cursor" / "hooks.json").stat().st_mtime_ns == c_mtime
    assert grok_path.stat().st_mtime_ns == g_mtime


def test_grok_home_isolation_fixture_scrubs_ambient_env():
    """Guard for conftest `_grok_home_isolation` (matches `_codex_home_isolation`)."""
    assert os.environ.get("TORTOISE_TEST_GROK_HOME_SCRUBBED") == "1"
    assert "GROK_HOME" not in os.environ


def test_grok_home_env_override_and_ambiguous_refusals(tmp_path, monkeypatch):
    from tortoise import capture_install
    from tortoise.capture_install import remove_capture

    home = tmp_path / "home"
    home.mkdir()

    # Empty GROK_HOME falls back to <home>/.grok.
    monkeypatch.setenv("GROK_HOME", "")
    assert capture_install.grok_home(home) == home / ".grok"
    assert hook_install.grok_home(home) == home / ".grok"

    # Valid absolute GROK_HOME is honored verbatim across install/detect/upgrade/remove.
    custom = tmp_path / "custom-grok-abs"
    monkeypatch.setenv("GROK_HOME", str(custom))
    assert capture_install.grok_home(home) == custom
    assert hook_install.grok_home(home) == custom
    res = install_capture("cursor", home=home)
    assert res.ok, res.error
    assert (home / ".cursor" / "hooks.json").is_file()
    assert (custom / "hooks" / "tortoise.json").is_file()
    assert not (home / ".grok").exists()
    assert hook_install.detect_install(home / ".cursor", "cursor", home=home) == []
    assert hook_install.upgrade_install(home / ".cursor", "cursor", home=home).ok
    rem = remove_capture("cursor", home=home, include_inject=True)
    assert rem.ok, rem.error
    assert not (custom / "hooks" / "tortoise.json").exists()

    # Ambiguous values (relative, tilde, padded whitespace) are refused cleanly
    # rather than silently rewriting what Grok Build reads verbatim, and invalid
    # raw GROK_HOME values are never echoed back in diagnostics.
    sentinel_raw = "dummy-grok-invalid"
    h_red = tmp_path / "amb-redacted"
    h_red.mkdir()
    monkeypatch.setenv("GROK_HOME", sentinel_raw)
    with pytest.raises(ValueError) as exc_hi:
        hook_install.grok_home(h_red)
    assert "GROK_HOME" in str(exc_hi.value) and sentinel_raw not in str(exc_hi.value)
    red_inst = install_capture("cursor", home=h_red)
    red_rm = remove_capture("cursor", home=h_red)
    red_up = hook_install.upgrade_install(h_red / ".cursor", "cursor", home=h_red)
    red_findings = hook_install.detect_install(h_red / ".cursor", "cursor", home=h_red)
    red_diag = " ".join([
        red_inst.error or "",
        red_rm.error or "",
        red_up.refused or "",
        *(f.detail for f in red_findings),
    ])
    assert not red_inst.ok and not red_rm.ok and red_up.refused is not None
    assert "GROK_HOME" in red_diag and sentinel_raw not in red_diag, red_diag

    for raw in ("rel-grok", "~/tilde-grok", f"  {tmp_path / 'padded'}  ", "   "):
        h = tmp_path / f"amb-{abs(hash(raw)) % 100000}"
        h.mkdir(exist_ok=True)
        monkeypatch.setenv("GROK_HOME", raw)
        with pytest.raises(ValueError, match="GROK_HOME"):
            capture_install.grok_home(h)
        with pytest.raises(ValueError, match="GROK_HOME"):
            hook_install.grok_home(h)
        inst = install_capture("cursor", home=h)
        assert not inst.ok and "GROK_HOME" in (inst.error or ""), (raw, inst)
        assert not (h / ".cursor").exists(), (raw, "wrote .cursor on ambiguous GROK_HOME")
        rm = remove_capture("cursor", home=h)
        assert not rm.ok and "GROK_HOME" in (rm.error or ""), (raw, rm)
        up = hook_install.upgrade_install(h / ".cursor", "cursor", home=h)
        assert up.refused is not None and "GROK_HOME" in up.refused, (raw, up)
        findings = hook_install.detect_install(h / ".cursor", "cursor", home=h)
        assert any(f.kind == "unreadable-settings" and f.blocking and "GROK_HOME" in f.detail for f in findings), (
            raw, findings,
        )

    # Parent traversal ("..") in GROK_HOME must be refused BEFORE creating any
    # missing parent directory that would expose existing ~/.grok config.
    h_trav = tmp_path / "trav-home"
    trav_gp = h_trav / ".grok" / "hooks" / "tortoise.json"
    trav_gp.parent.mkdir(parents=True)
    trav_raw = json.dumps({
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "/bin/keep"}]}]}
    })
    trav_gp.write_text(trav_raw, encoding="utf-8")
    (h_trav / "existing_sub").mkdir()
    for raw_trav in (
        str(h_trav / "missing" / ".." / ".grok"),
        str(h_trav / "existing_sub" / ".." / ".grok"),
    ):
        monkeypatch.setenv("GROK_HOME", raw_trav)
        with pytest.raises(ValueError, match="parent traversal"):
            capture_install.grok_home(h_trav)
        with pytest.raises(ValueError, match="parent traversal"):
            hook_install.grok_home(h_trav)
        inst_t = install_capture("cursor", home=h_trav)
        assert not inst_t.ok and "parent traversal" in (inst_t.error or ""), (raw_trav, inst_t)
        assert not (h_trav / "missing").exists(), (raw_trav, "created missing dir before ..")
        assert trav_gp.read_text(encoding="utf-8") == trav_raw
        up_t = hook_install.upgrade_install(h_trav / ".cursor", "cursor", home=h_trav)
        assert up_t.refused is not None and "parent traversal" in up_t.refused, (raw_trav, up_t)
        rm_t = remove_capture("cursor", home=h_trav)
        assert not rm_t.ok and "parent traversal" in (rm_t.error or ""), (raw_trav, rm_t)
        trav_findings = hook_install.detect_install(h_trav / ".cursor", "cursor", home=h_trav)
        assert any(
            f.kind == "unreadable-settings" and f.blocking and f.source == "companion"
            for f in trav_findings
        ), (raw_trav, trav_findings)
    monkeypatch.delenv("GROK_HOME", raising=False)


def test_grok_companion_symlink_loop_home_refuses_instead_of_raising(tmp_path, monkeypatch):
    """A symlinked-home loop must produce refusals, never an uncaught RuntimeError.

    Py3.12 ``Path.resolve(strict=True)`` raises RuntimeError (not OSError) on a
    symlink loop, so ``grok_home`` / ``_companion_root`` must not let it escape
    the public install/detect/upgrade/remove surface.
    """
    from tortoise.capture_install import remove_capture
    from tortoise.session_verify import _static_findings

    loop = tmp_path / "loop"
    os.symlink(str(loop), str(loop))

    assert hook_install.grok_home(loop) == loop / ".grok"

    findings = hook_install.detect_install(loop / ".cursor", "cursor", home=loop)
    assert any(f.kind == "symlinked-settings" and f.blocking for f in findings), findings
    up = hook_install.upgrade_install(loop / ".cursor", "cursor", home=loop)
    assert not up.ok and "symlink" in (up.refused or ""), up
    assert not install_capture("cursor", home=loop).ok
    assert not remove_capture("cursor", home=loop).ok
    assert _static_findings("cursor", loop / ".cursor", home=loop)


def test_grok_companion_explicit_dir_never_leaks_to_live_grok_home(tmp_path, monkeypatch):
    """Explicit --dir (home=None) must never read or plan writes to live $GROK_HOME."""
    live_grok = tmp_path / "live_grok"
    monkeypatch.setenv("GROK_HOME", str(live_grok))

    for scratch in (tmp_path / "scratch", tmp_path / "scratch2" / ".cursor"):
        scratch.mkdir(parents=True, exist_ok=True)
        findings = hook_install.detect_install(scratch, "cursor")
        assert not any(str(live_grok) in f.detail for f in findings), (scratch, findings)
        dry = hook_install.upgrade_install(scratch, "cursor", dry_run=True)
        assert dry.ok, dry.refused
        assert not any(str(live_grok) in a for a in dry.actions), (scratch, dry.actions)
        up = hook_install.upgrade_install(scratch, "cursor")
        assert up.ok, up.refused
        assert not live_grok.exists(), (scratch, "touched live GROK_HOME")

    cli_scratch = tmp_path / "cli_scratch"
    cli_scratch.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path / "cli_home"),
        "GROK_HOME": str(live_grok),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade", "--harness", "cursor",
         "--dir", str(cli_scratch), "--dry-run"],
        env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert str(live_grok) not in (proc.stdout + proc.stderr)
    assert not live_grok.exists()


@pytest.mark.parametrize("dirname,should_quote", [
    ("plain", False),
    ("bob's(dir)", False),
    ("My Home", True),
])
def test_grok_companion_command_quoting_matches_upstream_runner(
    tmp_path, monkeypatch, dirname, should_quote
):
    from tortoise.capture_install import remove_capture

    home = tmp_path / dirname
    home.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    res = install_capture("cursor", home=home)
    assert res.ok, res.error

    grok_path = home / ".grok" / "hooks" / "tortoise.json"
    grok_doc = json.loads(grok_path.read_text(encoding="utf-8"))
    raw_script = str(home / ".cursor" / "hooks" / "tortoise-session-end.sh")
    expected_cmd = shlex.quote(raw_script) if should_quote else raw_script
    assert grok_doc["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == expected_cmd

    # Idempotent reinstall + clean detect + full remove even with quotes/parens/spaces.
    assert hook_install.detect_install(home / ".cursor", "cursor") == []
    again = install_capture("cursor", home=home)
    assert again.ok and again.changed is False, again.actions
    rem = remove_capture("cursor", home=home, include_inject=True)
    assert rem.ok, rem.error
    assert not grok_path.exists()


def test_grok_companion_preserves_foreign_and_refuses_bad_shapes_atomically(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Foreign top-level key, known event, unknown event (skipped by Grok),
    # timeout: 0 (event default), and sibling handler survive merge/detect/upgrade/remove.
    from tortoise.capture_install import remove_capture

    home_ok = tmp_path / "ok"
    grok_ok = home_ok / ".grok" / "hooks" / "tortoise.json"
    grok_ok.parent.mkdir(parents=True)
    grok_ok.write_text(json.dumps({
        "note": "keep",
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/bin/guard"}]}],
            "FutureCustomEvent": {"arbitrary": 123},
            "SessionEnd": [{"hooks": [{"type": "command", "command": "/bin/other-end", "timeout": 0}]}],
        },
    }), encoding="utf-8")
    res_ok = install_capture("cursor", home=home_ok)
    assert res_ok.ok, res_ok.error
    merged = json.loads(grok_ok.read_text(encoding="utf-8"))
    assert merged["note"] == "keep"
    assert merged["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/bin/guard"
    assert merged["hooks"]["FutureCustomEvent"] == {"arbitrary": 123}
    assert merged["hooks"]["SessionEnd"][0]["hooks"][0] == {
        "type": "command", "command": "/bin/other-end", "timeout": 0,
    }
    assert len(merged["hooks"]["SessionEnd"]) == 2
    assert hook_install.detect_install(home_ok / ".cursor", "cursor", home=home_ok) == []
    assert hook_install.upgrade_install(home_ok / ".cursor", "cursor", home=home_ok).ok
    assert remove_capture("cursor", home=home_ok).ok
    after_rm = json.loads(grok_ok.read_text(encoding="utf-8"))
    assert after_rm["hooks"]["FutureCustomEvent"] == {"arbitrary": 123}
    assert after_rm["hooks"]["SessionEnd"] == [
        {"hooks": [{"type": "command", "command": "/bin/other-end", "timeout": 0}]}
    ]

    # Invalid Grok shapes refuse BEFORE writing Cursor scripts or hooks.json,
    # and detect_install reports settings-unreadable-entry for every one.
    bad_docs = [
        {"hooks": {"SessionEnd": [{"command": "/flat"}]}},
        {"hooks": {"SessionEnd": {"hooks": []}}},
        {"hooks": {"SessionEnd": [{"matcher": 123, "hooks": []}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "bogus", "command": "/x"}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "url": False}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "http", "url": "https://example.test", "command": 123}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "timeout": True}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "timeout": 1.5}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "timeout": -1}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "timeout": 1 << 64}]}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "env": {"K": 1}}]}]}},
    ]
    for i, doc in enumerate(bad_docs):
        h = tmp_path / f"bad-{i}"
        gp = h / ".grok" / "hooks" / "tortoise.json"
        gp.parent.mkdir(parents=True)
        gp.write_text(json.dumps(doc), encoding="utf-8")
        res = install_capture("cursor", home=h)
        assert not res.ok, (i, doc, res.actions)
        assert not (h / ".cursor").exists(), (i, "wrote .cursor despite invalid tortoise.json")
        findings = hook_install.detect_install(h / ".cursor", "cursor", home=h)
        assert any(f.kind == "settings-unreadable-entry" for f in findings), (i, doc, findings)

    # Malformed Cursor hooks.json entry mentioning "Grok Build" must keep primary
    # provenance and never leak env secrets into findings or upgrade_install refusal.
    h_cur_sec = tmp_path / "cursor-primary-secret"
    (h_cur_sec / ".cursor").mkdir(parents=True)
    cur_secret = "cursor-secret-888"
    (h_cur_sec / ".cursor" / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {
            "sessionEnd": [{"name": "Grok Build", "env": {"API_TOKEN": cur_secret}}],
        },
    }), encoding="utf-8")
    cur_findings = hook_install.detect_install(h_cur_sec / ".cursor", "cursor", home=h_cur_sec)
    cur_up = hook_install.upgrade_install(h_cur_sec / ".cursor", "cursor", home=h_cur_sec)
    assert any(
        f.kind == "settings-unreadable-entry" and f.source == "primary"
        for f in cur_findings
    ), cur_findings
    assert cur_up.refused == (
        "Refusing: the settings file has a malformed hooks entry — fix "
        "it manually, then re-run"
    ), cur_up.refused
    cur_diag = " ".join([*(f.detail for f in cur_findings), cur_up.refused or ""])
    assert cur_secret not in cur_diag, cur_diag

    # Even when a primary Cursor finding legitimately contains "Grok Build"
    # (unknown event name), upgrade_install routes by Finding.source == "primary".
    h_cur_unk = tmp_path / "cursor-primary-unknown-event"
    (h_cur_unk / ".cursor").mkdir(parents=True)
    (h_cur_unk / ".cursor" / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"Grok Build": []},
    }), encoding="utf-8")
    unk_findings = hook_install.detect_install(h_cur_unk / ".cursor", "cursor", home=h_cur_unk)
    assert any(
        f.kind == "settings-unreadable-entry"
        and f.source == "primary"
        and "Grok Build" in f.detail
        for f in unk_findings
    ), unk_findings
    unk_up = hook_install.upgrade_install(h_cur_unk / ".cursor", "cursor", home=h_cur_unk)
    assert unk_up.refused == (
        "Refusing: the settings file has a malformed hooks entry — fix "
        "it manually, then re-run"
    ), unk_up.refused

    # Malformed handler/group shapes must NOT leak env values into diagnostics.
    secret = "sentinel-secret-999"
    for label, doc in (
        (
            "missing-type-handler",
            {"hooks": {"SessionEnd": [{"hooks": [{"command": "/x", "env": {"API_TOKEN": secret}}]}]}},
        ),
        (
            "flat-group",
            {"hooks": {"SessionEnd": [{"command": "/flat", "env": {"API_TOKEN": secret}}]}},
        ),
    ):
        h_sec = tmp_path / f"redact-{label}"
        h_sec.mkdir()
        assert install_capture("cursor", home=h_sec).ok
        gp_sec = h_sec / ".grok" / "hooks" / "tortoise.json"
        gp_sec.write_text(json.dumps(doc), encoding="utf-8")
        sec_findings = hook_install.detect_install(h_sec / ".cursor", "cursor", home=h_sec)
        assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in sec_findings), (
            label, sec_findings,
        )
        sec_up = hook_install.upgrade_install(h_sec / ".cursor", "cursor", home=h_sec)
        assert sec_up.refused is not None
        sec_inst = install_capture("cursor", home=h_sec)
        assert not sec_inst.ok
        sec_rm = remove_capture("cursor", home=h_sec)
        assert not sec_rm.ok
        sec_diag = " ".join([
            *(f.detail for f in sec_findings),
            sec_up.refused or "",
            sec_inst.error or "",
            sec_rm.error or "",
        ])
        assert secret not in sec_diag, (label, sec_diag)

    # Non-finite JSON numbers (e.g. 1e999 -> Infinity), explicit "hooks": null,
    # lone UTF-16 surrogates, f64-overflowing integers, >127-deep nesting,
    # integer "-0" timeouts, and shadowed invalid duplicate-key values are all
    # rejected across all four operations without touching .cursor.
    from tortoise.capture_install import remove_capture as _rm_cap
    for raw_label, raw_json in (
        ("nonfinite", '{"hooks": {"FutureCustomEvent": 1e999}}'),
        ("hooks-null", '{"hooks": null}'),
        ("surrogate", '{"note": "\\ud800", "hooks": {}}'),
        ("huge-int", '{"note": ' + ("1" + "0" * 309) + ', "hooks": {}}'),
        ("deep-nest", '{"note": ' + ("[" * 130) + "0" + ("]" * 130) + ', "hooks": {}}'),
        (
            "surrogate-then-deep",
            '{"a": "\\ud800", "b": ' + ("[" * 20000) + "0" + ("]" * 20000) + ', "hooks": {}}',
        ),
        ("neg-zero-timeout", '{"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "/x", "timeout": -0}]}]}}'),
        ("shadowed-surrogate", '{"note": "\\ud800", "note": "ok", "hooks": {}}'),
        ("shadowed-nonfinite", '{"note": 1e999, "note": null, "hooks": {}}'),
    ):
        h = tmp_path / f"raw-{raw_label}"
        h.mkdir()
        gp = h / ".grok" / "hooks" / "tortoise.json"
        gp.parent.mkdir(parents=True)
        gp.write_text(raw_json, encoding="utf-8")
        inst = install_capture("cursor", home=h)
        assert not inst.ok, (raw_label, inst.actions)
        assert not (h / ".cursor").exists(), (raw_label, "wrote .cursor on bad raw json")
        findings = hook_install.detect_install(h / ".cursor", "cursor", home=h)
        assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in findings), (
            raw_label, findings,
        )
        if raw_label == "surrogate-then-deep":
            assert any("nesting limit" in f.detail for f in findings), findings
            assert "nesting limit" in (inst.error or ""), inst.error
        assert hook_install.upgrade_install(h / ".cursor", "cursor", home=h).refused is not None

        h_rm = tmp_path / f"raw-rm-{raw_label}"
        h_rm.mkdir()
        assert install_capture("cursor", home=h_rm).ok
        gp_rm = h_rm / ".grok" / "hooks" / "tortoise.json"
        cursor_before = (h_rm / ".cursor" / "hooks.json").read_text(encoding="utf-8")
        gp_rm.write_text(raw_json, encoding="utf-8")
        rm = _rm_cap("cursor", home=h_rm)
        assert not rm.ok, (raw_label, rm.actions)
        assert (h_rm / ".cursor" / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (h_rm / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()

    # Valid UTF-16 surrogate pairs (e.g. 😀) are accepted.
    h_pair = tmp_path / "raw-valid-pair"
    h_pair.mkdir()
    gp_pair = h_pair / ".grok" / "hooks" / "tortoise.json"
    gp_pair.parent.mkdir(parents=True)
    gp_pair.write_text('{"note": "\\ud83d\\ude00", "hooks": {}}', encoding="utf-8")
    assert install_capture("cursor", home=h_pair).ok

    # Symlinked GROK_HOME, hooks dir, tortoise.json, and non-dir are all refused atomically.
    outside = tmp_path / "outside"
    outside.mkdir()
    for kind in ("grok_home", "hooks_dir", "file", "dir_at_file"):
        h = tmp_path / f"sym-{kind}"
        h.mkdir()
        if kind == "grok_home":
            (h / ".grok").symlink_to(outside)
        elif kind == "hooks_dir":
            (h / ".grok").mkdir()
            (h / ".grok" / "hooks").symlink_to(outside)
        elif kind == "file":
            (h / ".grok" / "hooks").mkdir(parents=True)
            target = outside / "target.json"
            target.write_text("{}", encoding="utf-8")
            (h / ".grok" / "hooks" / "tortoise.json").symlink_to(target)
        else:
            (h / ".grok" / "hooks" / "tortoise.json").mkdir(parents=True)
        res = install_capture("cursor", home=h)
        assert not res.ok, (kind, res.actions)
        assert not (h / ".cursor").exists(), (kind, "wrote .cursor despite bad target")

    # Ancestor symlink above GROK_HOME (/outside/alias/config where `alias` is a
    # symlink and `config` is a real directory) is refused across install/detect/upgrade.
    real_dir = tmp_path / "real_target"
    (real_dir / "config").mkdir(parents=True)
    alias = outside / "alias"
    alias.symlink_to(real_dir)
    anc_home = tmp_path / "anc_home"
    anc_home.mkdir()
    monkeypatch.setenv("GROK_HOME", str(alias / "config"))
    res_anc = install_capture("cursor", home=anc_home)
    assert not res_anc.ok, res_anc.actions
    assert not (anc_home / ".cursor").exists()
    anc_findings = hook_install.detect_install(anc_home / ".cursor", "cursor", home=anc_home)
    assert any(f.kind == "symlinked-settings" and f.blocking for f in anc_findings), anc_findings
    assert hook_install.upgrade_install(anc_home / ".cursor", "cursor", home=anc_home).refused is not None


def test_grok_companion_detect_upgrade_hardlink_and_dry_run(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    root = home / ".cursor"
    grok_path = home / ".grok" / "hooks" / "tortoise.json"

    # dry_run install writes nothing.
    dry = install_capture("cursor", home=home, dry_run=True)
    assert dry.ok and dry.changed is True
    assert not (home / ".grok").exists()
    assert not root.exists()

    assert install_capture("cursor", home=home).ok

    # Pre-#17287 install missing tortoise.json -> blocking drift -> upgrade creates it.
    grok_path.unlink()
    kinds = {f.kind for f in hook_install.detect_install(root, "cursor")}
    assert "missing-hook-entry" in kinds, kinds
    dry_up = hook_install.upgrade_install(root, "cursor", dry_run=True)
    assert dry_up.ok and not grok_path.exists()
    up = hook_install.upgrade_install(root, "cursor")
    assert up.ok and grok_path.is_file(), up.refused
    assert hook_install.detect_install(root, "cursor") == []

    # Stale relative command -> settings-stale-command -> upgrade repairs.
    doc = json.loads(grok_path.read_text(encoding="utf-8"))
    doc["hooks"]["SessionEnd"][0]["hooks"][0]["command"] = "../../.cursor/hooks/tortoise-session-end.sh"
    grok_path.write_text(json.dumps(doc), encoding="utf-8")
    assert any(f.kind == "settings-stale-command" for f in hook_install.detect_install(root, "cursor"))
    assert hook_install.upgrade_install(root, "cursor").ok
    assert json.loads(grok_path.read_text(encoding="utf-8"))["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == str(
        root / "hooks" / "tortoise-session-end.sh"
    )
    assert hook_install.detect_install(root, "cursor") == []

    # Hard-linked tortoise.json (st_nlink == 2) -> blocking settings-hardlinked -> upgrade breaks link.
    alias = tmp_path / "alias.json"
    os.link(grok_path, alias)
    assert grok_path.stat().st_nlink == 2
    hl_findings = [f for f in hook_install.detect_install(root, "cursor") if f.kind == "settings-hardlinked"]
    assert hl_findings and hl_findings[0].blocking
    assert hook_install.upgrade_install(root, "cursor").ok
    assert grok_path.stat().st_nlink == 1
    assert hook_install.detect_install(root, "cursor") == []

    # Malformed flat entry in tortoise.json -> settings-unreadable-entry and upgrade refuses.
    grok_path.write_text(json.dumps({"hooks": {"SessionEnd": [{"command": "/flat"}]}}), encoding="utf-8")
    assert any(f.kind == "settings-unreadable-entry" for f in hook_install.detect_install(root, "cursor"))
    refused = hook_install.upgrade_install(root, "cursor")
    assert refused.refused is not None

    # Valid (non-broken) symlink at tortoise.json -> blocking symlinked-settings and upgrade refuses.
    valid_target = tmp_path / "valid-target.json"
    valid_target.write_text("{}", encoding="utf-8")
    grok_path.unlink()
    grok_path.symlink_to(valid_target)
    valid_sym_findings = [f for f in hook_install.detect_install(root, "cursor") if f.kind == "symlinked-settings"]
    assert valid_sym_findings and valid_sym_findings[0].blocking
    assert hook_install.upgrade_install(root, "cursor").refused is not None

    # Broken symlink at tortoise.json -> blocking symlinked-settings.
    grok_path.unlink()
    grok_path.symlink_to(tmp_path / "missing-target.json")
    sym_findings = [f for f in hook_install.detect_install(root, "cursor") if f.kind == "symlinked-settings"]
    assert sym_findings and sym_findings[0].blocking

    # Impossible destination (GROK_HOME=/dev/null) refuses on dry_run for BOTH install and upgrade.
    null_home = tmp_path / "null-home"
    null_home.mkdir()
    monkeypatch.setenv("GROK_HOME", "/dev/null")
    dry_inst_null = install_capture("cursor", home=null_home, dry_run=True)
    assert not dry_inst_null.ok, dry_inst_null.actions
    dry_up_null = hook_install.upgrade_install(null_home / ".cursor", "cursor", dry_run=True, home=null_home)
    assert not dry_up_null.ok and dry_up_null.refused is not None, dry_up_null.actions

    # Listable but read-only hooks/ dir (mode 0555): discoverability passes, so
    # dry_run refusal must come from _preflight_dir_probe rather than ENOTDIR.
    if os.geteuid() != 0:
        ro_home = tmp_path / "ro-hooks-home"
        ro_home.mkdir()
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=ro_home).ok
        ro_hooks_dir = ro_home / ".grok" / "hooks"
        (ro_hooks_dir / "tortoise.json").unlink()
        ro_hooks_dir.chmod(0o555)
        try:
            dry_up_ro = hook_install.upgrade_install(
                ro_home / ".cursor", "cursor", dry_run=True, home=ro_home,
            )
            assert not dry_up_ro.ok and dry_up_ro.refused is not None, dry_up_ro.actions
            assert "not writable" in dry_up_ro.refused, dry_up_ro.refused
        finally:
            ro_hooks_dir.chmod(0o755)


def test_grok_companion_remove_capture_decoupling_and_refusal(tmp_path, monkeypatch):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    # Remove when tortoise.json does not exist must not create ~/.grok/.
    empty_home = tmp_path / "empty"
    empty_home.mkdir()
    assert remove_capture("cursor", home=empty_home).ok
    assert not (empty_home / ".grok").exists()

    # record off (include_inject=False): drops SessionEnd, keeps SessionStart.
    home = tmp_path / "home"
    home.mkdir()
    assert install_capture("cursor", home=home).ok
    grok_path = home / ".grok" / "hooks" / "tortoise.json"
    dry_rem = remove_capture("cursor", home=home, dry_run=True)
    assert dry_rem.ok and "SessionEnd" in json.loads(grok_path.read_text(encoding="utf-8"))["hooks"]

    rem = remove_capture("cursor", home=home)
    assert rem.ok, rem.error
    doc = json.loads(grok_path.read_text(encoding="utf-8"))
    assert "SessionEnd" not in doc["hooks"]
    assert "SessionStart" in doc["hooks"]

    # Full remove with foreign event preserves file; without foreign event unlinks it.
    doc["hooks"]["PreToolUse"] = [{"hooks": [{"type": "command", "command": "/bin/guard"}]}]
    grok_path.write_text(json.dumps(doc), encoding="utf-8")
    assert remove_capture("cursor", home=home, include_inject=True).ok
    assert grok_path.is_file()
    kept = json.loads(grok_path.read_text(encoding="utf-8"))
    assert "SessionStart" not in kept["hooks"]
    assert "PreToolUse" in kept["hooks"]

    home_clean = tmp_path / "clean"
    home_clean.mkdir()
    assert install_capture("cursor", home=home_clean).ok
    clean_grok = home_clean / ".grok" / "hooks" / "tortoise.json"
    assert remove_capture("cursor", home=home_clean, include_inject=True).ok
    assert not clean_grok.exists()

    # Symlinked (even in-root) or malformed tortoise.json refuses BEFORE deleting
    # session-end script or touching ~/.cursor/hooks.json.
    for kind in ("symlink", "in_root_symlink", "malformed", "flat", "bad_hooks"):
        h = tmp_path / f"refuse-{kind}"
        h.mkdir()
        assert install_capture("cursor", home=h).ok
        gp = h / ".grok" / "hooks" / "tortoise.json"
        cursor_before = (h / ".cursor" / "hooks.json").read_text(encoding="utf-8")
        if kind == "symlink":
            outside = tmp_path / "outside-rem.json"
            outside.write_text("{}", encoding="utf-8")
            gp.unlink()
            gp.symlink_to(outside)
        elif kind == "in_root_symlink":
            target = h / ".grok" / "other.json"
            target.write_text("{}", encoding="utf-8")
            gp.unlink()
            gp.symlink_to(target)
        elif kind == "flat":
            gp.write_text(json.dumps({"hooks": {"SessionEnd": [{"command": "/flat"}]}}), encoding="utf-8")
        elif kind == "bad_hooks":
            gp.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": "wrong"}]}}), encoding="utf-8")
        else:
            gp.write_text('{"hooks": {"SessionEnd": "bad"}}', encoding="utf-8")
        res = remove_capture("cursor", home=h)
        assert not res.ok, (kind, res.actions)
        assert (h / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
        assert (h / ".cursor" / "hooks.json").read_text(encoding="utf-8") == cursor_before

    # References under other known Grok events (e.g. Stop) refuse removal before
    # deleting the script or modifying ~/.cursor/hooks.json.
    for ev_label, fmt in (
        ("stop-compound", "audit && {end}"),
        ("stop-bare", "{end}"),
    ):
        h_ev = tmp_path / ev_label
        h_ev.mkdir()
        assert install_capture("cursor", home=h_ev).ok
        gp_ev = h_ev / ".grok" / "hooks" / "tortoise.json"
        end_ev = str(h_ev / ".cursor" / "hooks" / "tortoise-session-end.sh")
        cursor_before_ev = (h_ev / ".cursor" / "hooks.json").read_text(encoding="utf-8")
        doc_ev = json.loads(gp_ev.read_text(encoding="utf-8"))
        doc_ev["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": fmt.format(end=end_ev)}]}]
        gp_ev.write_text(json.dumps(doc_ev), encoding="utf-8")
        dry_ev = remove_capture("cursor", home=h_ev, dry_run=True)
        assert not dry_ev.ok, (ev_label, dry_ev.actions)
        rm_ev = remove_capture("cursor", home=h_ev)
        assert not rm_ev.ok, (ev_label, rm_ev.actions)
        assert (h_ev / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
        assert (h_ev / ".cursor" / "hooks.json").read_text(encoding="utf-8") == cursor_before_ev

    # Removing under a DIFFERENT $GROK_HOME still clears the default
    # <home>/.grok registration the install wrote — no companion file is left
    # pointing at a deleted script.
    h_env = tmp_path / "remove-env-changed"
    h_env.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_env).ok
    default_comp = h_env / ".grok" / "hooks" / "tortoise.json"
    assert default_comp.is_file()
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "other-grok"))
    assert remove_capture("cursor", home=h_env, include_inject=True).ok
    assert not (h_env / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    assert not default_comp.exists()

    # Same-root dedup: primary and default roots (and primary + ledger for custom)
    # resolve to one (parent_dev, parent_ino, name) entry and never double-unlink.
    h_same = tmp_path / "remove-same-root"
    h_same.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_same).ok
    rem_same = remove_capture("cursor", home=h_same, include_inject=True)
    assert rem_same.ok, rem_same.error
    assert not (h_same / ".grok" / "hooks" / "tortoise.json").exists()
    assert not (h_same / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()

    h_same_custom = tmp_path / "remove-same-custom"
    h_same_custom.mkdir()
    custom_same = tmp_path / "custom-same-grok"
    monkeypatch.setenv("GROK_HOME", str(custom_same))
    assert install_capture("cursor", home=h_same_custom).ok
    rem_same_custom = remove_capture("cursor", home=h_same_custom, include_inject=True)
    assert rem_same_custom.ok, rem_same_custom.error
    assert not (custom_same / "hooks" / "tortoise.json").exists()
    assert not (h_same_custom / ".tortoise" / "grok-companion-roots.json").exists()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Inaccessible (EACCES) second root must refuse removal BEFORE deleting scripts
    # or touching ~/.cursor/hooks.json (even when running as root).
    import errno as _errno
    h_eacces = tmp_path / "remove-eacces"
    h_eacces.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_eacces).ok
    eacces_comp = h_eacces / ".grok" / "hooks" / "tortoise.json"
    eacces_cursor_before = (h_eacces / ".cursor" / "hooks.json").read_text(encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "other-grok-eacces"))
    real_lstat = os.lstat

    def deny_lstat(path, *args, **kwargs):
        if Path(path) == eacces_comp:
            raise PermissionError(_errno.EACCES, "denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", deny_lstat)
    rm_eacces = remove_capture("cursor", home=h_eacces, include_inject=True)
    assert not rm_eacces.ok, rm_eacces.actions
    assert (h_eacces / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
    assert (h_eacces / ".cursor" / "hooks.json").read_text(encoding="utf-8") == eacces_cursor_before
    monkeypatch.setattr(os, "lstat", real_lstat)
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Switching away from a custom $GROK_HOME (unsetting or changing to another dir)
    # still removes registrations via the persisted companion-root ledger, pruning
    # only once the companion file is actually gone.
    h_ledger = tmp_path / "remove-ledger"
    h_ledger.mkdir()
    custom_ledger = tmp_path / "custom-ledger-grok"
    monkeypatch.setenv("GROK_HOME", str(custom_ledger))
    assert install_capture("cursor", home=h_ledger).ok
    ledger_comp = custom_ledger / "hooks" / "tortoise.json"
    ledger_file = h_ledger / ".tortoise" / "grok-companion-roots.json"
    assert ledger_comp.is_file() and ledger_file.is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)
    rm_cap_only = remove_capture("cursor", home=h_ledger, include_inject=False)
    assert rm_cap_only.ok, rm_cap_only.error
    mid_ledger = json.loads(ledger_comp.read_text(encoding="utf-8"))
    assert "SessionEnd" not in mid_ledger["hooks"]
    assert "SessionStart" in mid_ledger["hooks"]
    assert ledger_file.is_file()
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "third-grok"))
    rm_full = remove_capture("cursor", home=h_ledger, include_inject=True)
    assert rm_full.ok, rm_full.error
    assert not ledger_comp.exists()
    assert not ledger_file.exists()
    assert not (h_ledger / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    monkeypatch.delenv("GROK_HOME", raising=False)


def test_grok_companion_restrictive_matcher_repaired_preserving_siblings(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_HOME", raising=False)
    for repair in ("upgrade", "install"):
        home = tmp_path / repair
        home.mkdir()
        assert install_capture("cursor", home=home).ok
        root = home / ".cursor"
        grok_path = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        start_script = str(root / "hooks" / "tortoise-session-start.sh")

        grok_path.write_text(json.dumps({
            "hooks": {
                "SessionEnd": [{
                    "matcher": "^never$",
                    "hooks": [
                        {"type": "command", "command": "/bin/foreign"},
                        {
                            "type": "command",
                            "command": end_script,
                            "timeout": 19,
                            "env": {"HOME": "/alt/home"},
                        },
                    ],
                }],
                "SessionStart": [{
                    "matcher": "^never$",
                    "hooks": [{"type": "command", "command": start_script}],
                }],
            }
        }), encoding="utf-8")

        findings = hook_install.detect_install(root, "cursor", home=home)
        missing_events = {f.event for f in findings if f.kind == "missing-hook-entry" and f.blocking}
        assert missing_events == {"SessionEnd", "SessionStart"}, (repair, findings)

        if repair == "upgrade":
            up_res = hook_install.upgrade_install(root, "cursor", home=home)
            assert up_res.ok, up_res.refused
        else:
            inst_res = install_capture("cursor", home=home)
            assert inst_res.ok, inst_res.error
            assert any(
                "restrictive matcher" in a or "promoted" in a
                for a in inst_res.actions
            ), inst_res.actions

        repaired = json.loads(grok_path.read_text(encoding="utf-8"))
        assert repaired["hooks"]["SessionEnd"] == [
            {"matcher": "^never$", "hooks": [{"type": "command", "command": "/bin/foreign"}]},
            {"hooks": [{
                "type": "command",
                "command": end_script,
                "timeout": 19,
                "env": {"HOME": "/alt/home"},
            }]},
        ], (repair, repaired)
        assert repaired["hooks"]["SessionStart"] == [
            {"hooks": [{"type": "command", "command": start_script}]},
        ], (repair, repaired)
        assert hook_install.detect_install(root, "cursor", home=home) == []
        assert install_capture("cursor", home=home).changed is False

    # Empty string and "*" matchers are unconditional (MatcherKind::All).
    home_all = tmp_path / "all-matcher"
    home_all.mkdir()
    assert install_capture("cursor", home=home_all).ok
    root_all = home_all / ".cursor"
    gp_all = home_all / ".grok" / "hooks" / "tortoise.json"
    gp_all.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"matcher": "", "hooks": [{"type": "command", "command": str(root_all / "hooks" / "tortoise-session-end.sh")}]}],
            "SessionStart": [{"matcher": "*", "hooks": [{"type": "command", "command": str(root_all / "hooks" / "tortoise-session-start.sh")}]}],
        }
    }), encoding="utf-8")
    assert hook_install.detect_install(root_all, "cursor", home=home_all) == []


def test_grok_companion_event_aliases_dedup_and_remove(tmp_path, monkeypatch):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    root = home / ".cursor"
    grok_path = home / ".grok" / "hooks" / "tortoise.json"
    grok_path.parent.mkdir(parents=True)
    end_script = str(root / "hooks" / "tortoise-session-end.sh")
    start_script = str(root / "hooks" / "tortoise-session-start.sh")

    grok_path.write_text(json.dumps({
        "hooks": {
            "sessionEnd": [{"hooks": [{"type": "command", "command": end_script}]}],
            "session_start": [{"hooks": [{"type": "command", "command": start_script}]}],
        }
    }), encoding="utf-8")
    assert install_capture("cursor", home=home).ok
    doc = json.loads(grok_path.read_text(encoding="utf-8"))
    assert set(doc["hooks"]) == {"sessionEnd", "session_start"}, doc
    assert hook_install.detect_install(root, "cursor", home=home) == []
    assert install_capture("cursor", home=home).changed is False

    # Stale relative command under snake_case alias is repaired in place without duplicating.
    grok_path.write_text(json.dumps({
        "hooks": {
            "session_end": [{"hooks": [{"type": "command", "command": "../../.cursor/hooks/tortoise-session-end.sh"}]}],
            "session_start": [{"hooks": [{"type": "command", "command": start_script}]}],
        }
    }), encoding="utf-8")
    stale = [f for f in hook_install.detect_install(root, "cursor", home=home) if f.kind == "settings-stale-command"]
    assert stale and stale[0].event == "session_end", stale
    assert hook_install.upgrade_install(root, "cursor", home=home).ok
    repaired = json.loads(grok_path.read_text(encoding="utf-8"))
    assert set(repaired["hooks"]) == {"session_end", "session_start"}, repaired
    assert repaired["hooks"]["session_end"][0]["hooks"][0]["command"] == end_script

    # Decoupled remove drops session_end alias while preserving session_start; full remove unlinks.
    assert remove_capture("cursor", home=home).ok
    mid = json.loads(grok_path.read_text(encoding="utf-8"))
    assert set(mid["hooks"]) == {"session_start"}, mid
    assert remove_capture("cursor", home=home, include_inject=True).ok
    assert not grok_path.exists()

    # Duplicate unconditional entries across aliases with different matchers
    # (no matcher on SessionEnd vs matcher "*" + stale command on session_end)
    # are detected as blocking drift and consolidated by both upgrade and install
    # without touching foreign siblings.
    for repair in ("upgrade", "install"):
        h_dup = tmp_path / f"dup-{repair}"
        h_dup.mkdir()
        assert install_capture("cursor", home=h_dup).ok
        r_dup = h_dup / ".cursor"
        gp_dup = h_dup / ".grok" / "hooks" / "tortoise.json"
        end_dup = str(r_dup / "hooks" / "tortoise-session-end.sh")
        start_dup = str(r_dup / "hooks" / "tortoise-session-start.sh")
        gp_dup.write_text(json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": end_dup}]}],
                "session_end": [{
                    "matcher": "*",
                    "hooks": [
                        {"type": "command", "command": "/bin/foreign-end"},
                        {"type": "command", "command": "../../.cursor/hooks/tortoise-session-end.sh"},
                    ],
                }],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_dup}]}],
            }
        }), encoding="utf-8")
        dup_findings = hook_install.detect_install(r_dup, "cursor", home=h_dup)
        assert any(f.kind == "settings-duplicate-entry" and f.blocking for f in dup_findings), (
            repair, dup_findings,
        )
        assert any(f.kind == "settings-stale-command" and f.event == "session_end" for f in dup_findings), (
            repair, dup_findings,
        )
        if repair == "upgrade":
            assert hook_install.upgrade_install(r_dup, "cursor", home=h_dup).ok
        else:
            assert install_capture("cursor", home=h_dup).ok
        consolidated = json.loads(gp_dup.read_text(encoding="utf-8"))
        assert consolidated["hooks"]["SessionEnd"] == [
            {"hooks": [{"type": "command", "command": end_dup}]}
        ], (repair, consolidated)
        assert consolidated["hooks"]["session_end"] == [
            {"matcher": "*", "hooks": [{"type": "command", "command": "/bin/foreign-end"}]}
        ], (repair, consolidated)
        assert hook_install.detect_install(r_dup, "cursor", home=h_dup) == []

    # Finding #1 & #2: mixed matchers (no matcher vs ".*" and stale canonical vs
    # configured alias), disjoint restrictive-handler configs, and conflict refusal.
    h_cfg = tmp_path / "dup-cfg"
    h_cfg.mkdir()
    assert install_capture("cursor", home=h_cfg).ok
    r_cfg = h_cfg / ".cursor"
    gp_cfg = h_cfg / ".grok" / "hooks" / "tortoise.json"
    end_cfg = str(r_cfg / "hooks" / "tortoise-session-end.sh")
    start_cfg = str(r_cfg / "hooks" / "tortoise-session-start.sh")
    gp_cfg.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": "../../.cursor/hooks/tortoise-session-end.sh"}]}],
            "session_end": [{
                "matcher": ".*",
                "hooks": [{
                    "type": "command",
                    "command": end_cfg,
                    "timeout": 19,
                    "env": {"HOME": "/alt/home"},
                }],
            }],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_cfg}]}],
        }
    }), encoding="utf-8")
    mixed_findings = hook_install.detect_install(r_cfg, "cursor", home=h_cfg)
    assert any(f.kind == "settings-duplicate-entry" and f.blocking for f in mixed_findings), mixed_findings
    assert hook_install.upgrade_install(r_cfg, "cursor", home=h_cfg).ok
    merged_cfg = json.loads(gp_cfg.read_text(encoding="utf-8"))
    assert "session_end" not in merged_cfg["hooks"]
    assert merged_cfg["hooks"]["SessionEnd"] == [{
        "hooks": [{
            "type": "command",
            "command": end_cfg,
            "timeout": 19,
            "env": {"HOME": "/alt/home"},
        }],
    }], merged_cfg
    assert hook_install.detect_install(r_cfg, "cursor", home=h_cfg) == []

    # Two restrictive handlers with disjoint compatible configs preserve both fields.
    h_disj = tmp_path / "disjoint-restrict"
    h_disj.mkdir()
    assert install_capture("cursor", home=h_disj).ok
    r_disj = h_disj / ".cursor"
    gp_disj = h_disj / ".grok" / "hooks" / "tortoise.json"
    end_disj = str(r_disj / "hooks" / "tortoise-session-end.sh")
    start_disj = str(r_disj / "hooks" / "tortoise-session-start.sh")
    gp_disj.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [
                {"matcher": "^exit$", "hooks": [{"type": "command", "command": end_disj, "timeout": 19}]},
                {"matcher": "^ctrl_c$", "hooks": [{"type": "command", "command": end_disj, "env": {"HOME": "/alt/home"}}]},
            ],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_disj}]}],
        }
    }), encoding="utf-8")
    assert hook_install.upgrade_install(r_disj, "cursor", home=h_disj).ok
    merged_disj = json.loads(gp_disj.read_text(encoding="utf-8"))
    assert merged_disj["hooks"]["SessionEnd"] == [{
        "hooks": [{
            "type": "command",
            "command": end_disj,
            "timeout": 19,
            "env": {"HOME": "/alt/home"},
        }],
    }], merged_disj

    # Conflicting duplicate handler configs refuse cleanly without mutating tortoise.json
    # and never leak environment variable values into diagnostics.
    for label, h1, h2 in (
        ("timeout", {"type": "command", "command": end_cfg, "timeout": 10}, {"type": "command", "command": end_cfg, "timeout": 19}),
        ("env", {"type": "command", "command": end_cfg, "env": {"API_TOKEN": "dummy-val-aaa"}}, {"type": "command", "command": end_cfg, "env": {"API_TOKEN": "dummy-val-bbb"}}),
    ):
        h_conf = tmp_path / f"conf-{label}"
        h_conf.mkdir()
        assert install_capture("cursor", home=h_conf).ok
        r_conf = h_conf / ".cursor"
        gp_conf = h_conf / ".grok" / "hooks" / "tortoise.json"
        end_c = str(r_conf / "hooks" / "tortoise-session-end.sh")
        start_c = str(r_conf / "hooks" / "tortoise-session-start.sh")
        h1_c = {**h1, "command": end_c}
        h2_c = {**h2, "command": end_c}
        raw_conf = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [h1_c]}],
                "session_end": [{"matcher": "*", "hooks": [h2_c]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_c}]}],
            }
        })
        gp_conf.write_text(raw_conf, encoding="utf-8")
        conf_findings = hook_install.detect_install(r_conf, "cursor", home=h_conf)
        assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in conf_findings), (
            label, conf_findings,
        )
        up_conf = hook_install.upgrade_install(r_conf, "cursor", home=h_conf)
        assert up_conf.refused is not None
        inst_conf = install_capture("cursor", home=h_conf)
        assert not inst_conf.ok
        if label == "env":
            diag = " ".join([
                *(f.detail for f in conf_findings),
                up_conf.refused or "",
                inst_conf.error or "",
            ])
            assert "API_TOKEN" in diag, diag
            assert "dummy-val-aaa" not in diag, diag
            assert "dummy-val-bbb" not in diag, diag
        assert gp_conf.read_text(encoding="utf-8") == raw_conf

    # Restrictive-only conflicting handlers must emit a manual-fix finding
    # (never recommend `tortoise hooks upgrade`).
    h_rconf = tmp_path / "restrict-only-conflict"
    h_rconf.mkdir()
    assert install_capture("cursor", home=h_rconf).ok
    r_rconf = h_rconf / ".cursor"
    gp_rconf = h_rconf / ".grok" / "hooks" / "tortoise.json"
    end_rc = str(r_rconf / "hooks" / "tortoise-session-end.sh")
    start_rc = str(r_rconf / "hooks" / "tortoise-session-start.sh")
    gp_rconf.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [
                {"matcher": "^exit$", "hooks": [{"type": "command", "command": end_rc, "timeout": 10}]},
                {"matcher": "^ctrl_c$", "hooks": [{"type": "command", "command": end_rc, "timeout": 19}]},
            ],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_rc}]}],
        }
    }), encoding="utf-8")
    rconf_findings = hook_install.detect_install(r_rconf, "cursor", home=h_rconf)
    manual_conflicts = [
        f for f in rconf_findings
        if f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
    ]
    assert manual_conflicts, rconf_findings
    assert hook_install.upgrade_install(r_rconf, "cursor", home=h_rconf).refused is not None

    # Malformed companion-schema refusals must not echo the raw group/handler
    # dicts (env values and command strings would leak into diagnostics).
    h_mal = tmp_path / "malformed-secret"
    h_mal.mkdir()
    assert install_capture("cursor", home=h_mal).ok
    r_mal = h_mal / ".cursor"
    gp_mal = h_mal / ".grok" / "hooks" / "tortoise.json"
    gp_mal.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"command": "/x", "env": {"API_TOKEN": "dummy-aaa-bbb"}}],
        }
    }), encoding="utf-8")
    mal_findings = hook_install.detect_install(r_mal, "cursor", home=h_mal)
    mal_up = hook_install.upgrade_install(r_mal, "cursor", home=h_mal)
    mal_inst = install_capture("cursor", home=h_mal)
    mal_diag = " ".join([
        *(f.detail for f in mal_findings),
        mal_up.refused or "",
        mal_inst.error or "",
    ])
    assert any(f.kind == "settings-unreadable-entry" for f in mal_findings), mal_findings
    assert "dummy-aaa-bbb" not in mal_diag, mal_diag

    # Hard-linked companion files across distinct roots (parent_dev, parent_ino, name)
    # must BOTH be removed so unlinking the first never leaves a surviving 1-link
    # copy pointing at deleted hook scripts.
    h_hl = tmp_path / "remove-cross-root-hardlink"
    h_hl.mkdir()
    custom_hl = tmp_path / "custom-hl-grok"
    monkeypatch.setenv("GROK_HOME", str(custom_hl))
    assert install_capture("cursor", home=h_hl).ok
    custom_hl_comp = custom_hl / "hooks" / "tortoise.json"
    default_hl_comp = h_hl / ".grok" / "hooks" / "tortoise.json"
    default_hl_comp.parent.mkdir(parents=True)
    os.link(custom_hl_comp, default_hl_comp)
    assert custom_hl_comp.stat().st_nlink == 2
    hl_rem = remove_capture("cursor", home=h_hl, include_inject=True)
    assert hl_rem.ok, hl_rem.error
    assert not custom_hl_comp.exists()
    assert not default_hl_comp.exists()
    assert not (h_hl / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # A $GROK_HOME whose ancestor is not a directory (e.g. /dev/null) is a
    # manual fix: status must not advertise an upgrade that refuses.
    h_nd = tmp_path / "grok-not-a-dir"
    h_nd.mkdir()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_nd).ok
    monkeypatch.setenv("GROK_HOME", "/dev/null")
    nd_findings = hook_install.detect_install(h_nd / ".cursor", "cursor", home=h_nd)
    assert any(
        f.kind == "not-a-regular-file" and hook_install.is_manual_fix(f.kind)
        for f in nd_findings
    ), nd_findings
    assert not any(f.kind == "missing-hook-entry" for f in nd_findings), nd_findings

    # Install under a custom $GROK_HOME, then remove with $GROK_HOME unset: the
    # recorded root is still cleaned so no file points at a deleted script.
    h_rev = tmp_path / "remove-reverse"
    h_rev.mkdir()
    custom_rev = tmp_path / "custom-grok-rev"
    monkeypatch.setenv("GROK_HOME", str(custom_rev))
    assert install_capture("cursor", home=h_rev).ok
    custom_comp = custom_rev / "hooks" / "tortoise.json"
    assert custom_comp.is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)
    rev_rem = remove_capture("cursor", home=h_rev, include_inject=True)
    assert rev_rem.ok, rev_rem.error
    assert not custom_comp.exists()

    # `--dir <real home>/.cursor` is the real install: $GROK_HOME applies there
    # exactly as it does without --dir.
    h_dir = tmp_path / "dir-real-home"
    h_dir.mkdir()
    custom_dir = tmp_path / "grok-dir-custom"
    monkeypatch.setenv("HOME", str(h_dir))
    monkeypatch.setenv("GROK_HOME", str(custom_dir))
    assert install_capture("cursor", home=h_dir).ok
    assert (custom_dir / "hooks" / "tortoise.json").is_file()
    assert hook_install.detect_install(h_dir / ".cursor", "cursor") == []
    assert hook_install.upgrade_install(h_dir / ".cursor", "cursor").ok
    assert not (h_dir / ".grok" / "hooks" / "tortoise.json").exists()

    # A symlinked ~/.tortoise (dotfiles) is ordinary state: it must not block
    # removal, and the companion-root ledger still records/reads through it.
    h_sym = tmp_path / "symlinked-tortoise-home"
    h_sym.mkdir()
    ext_state = tmp_path / "dot-tortoise"
    ext_state.mkdir()
    (h_sym / ".tortoise").symlink_to(ext_state)
    monkeypatch.setenv("HOME", str(h_sym))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_sym).ok
    sym_rem = remove_capture("cursor", home=h_sym, include_inject=True)
    assert sym_rem.ok, sym_rem.error
    assert not (h_sym / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    custom_sym = tmp_path / "grok-sym-custom"
    monkeypatch.setenv("GROK_HOME", str(custom_sym))
    assert install_capture("cursor", home=h_sym).ok
    assert (ext_state / "grok-companion-roots.json").is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert remove_capture("cursor", home=h_sym, include_inject=True).ok
    assert not (custom_sym / "hooks" / "tortoise.json").exists()

    # `upgrade --dir <real home>/.cursor` records the custom companion root too,
    # so a later removal with $GROK_HOME unset cleans it.
    h_du = tmp_path / "upgrade-dir-record"
    h_du.mkdir()
    monkeypatch.setenv("HOME", str(h_du))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_du).ok
    (h_du / ".grok" / "hooks" / "tortoise.json").unlink()
    custom_du = tmp_path / "grok-upgrade-dir"
    monkeypatch.setenv("GROK_HOME", str(custom_du))
    assert hook_install.upgrade_install(h_du / ".cursor", "cursor").ok
    assert (custom_du / "hooks" / "tortoise.json").is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert remove_capture("cursor", home=h_du, include_inject=True).ok
    assert not (custom_du / "hooks" / "tortoise.json").exists()

    # Our script referenced under another known Grok event (Stop) must not
    # report clean — removal refuses that state.
    h_stop = tmp_path / "stop-event-ref"
    h_stop.mkdir()
    monkeypatch.setenv("HOME", str(h_stop))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_stop).ok
    gp_stop = h_stop / ".grok" / "hooks" / "tortoise.json"
    stop_doc = json.loads(gp_stop.read_text(encoding="utf-8"))
    stop_doc["hooks"]["Stop"] = [{
        "hooks": [{
            "type": "command",
            "command": str(h_stop / ".cursor" / "hooks" / "tortoise-session-end.sh"),
        }]
    }]
    gp_stop.write_text(json.dumps(stop_doc), encoding="utf-8")
    stop_findings = hook_install.detect_install(h_stop / ".cursor", "cursor", home=h_stop)
    assert any(
        f.kind == "settings-unreadable-entry" and hook_install.is_manual_fix(f.kind)
        for f in stop_findings
    ), stop_findings

    # A NUL byte in a handler command is a malformed file: a finding/refusal,
    # never an uncaught ValueError out of detect/upgrade.
    h_nul = tmp_path / "nul-command"
    h_nul.mkdir()
    monkeypatch.setenv("HOME", str(h_nul))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_nul).ok
    gp_nul = h_nul / ".grok" / "hooks" / "tortoise.json"
    gp_nul.write_text(json.dumps({
        "hooks": {"SessionEnd": [{"hooks": [{
            "type": "command",
            "command": "/tmp/a\u0000b/tortoise-session-end.sh",
        }]}]}
    }), encoding="utf-8")
    nul_findings = hook_install.detect_install(h_nul / ".cursor", "cursor", home=h_nul)
    assert any(f.kind == "settings-unreadable-entry" for f in nul_findings), nul_findings
    assert hook_install.upgrade_install(h_nul / ".cursor", "cursor", home=h_nul).refused is not None


def test_grok_companion_ledger_failures_and_unrelated_symlink(tmp_path, monkeypatch):
    """Companion-root ledger failures refuse before writes; an unrelated
    symlinked ``~/.grok`` no longer blocks removal."""
    from tortoise.capture_install import remove_capture

    # 1. Unwritable ~/.tortoise cannot record a custom root: refuse BEFORE the
    #    companion file is written (on both install and upgrade, real and dry-run),
    #    so no later `record off` leaves a dangling registration.
    if os.geteuid() != 0:
        h_ro = tmp_path / "ro-tortoise"
        h_ro.mkdir()
        monkeypatch.setenv("HOME", str(h_ro))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_ro).ok
        (h_ro / ".tortoise").mkdir(exist_ok=True)
        custom_ro = tmp_path / "custom-ro"
        monkeypatch.setenv("GROK_HOME", str(custom_ro))
        os.chmod(h_ro / ".tortoise", 0o555)
        try:
            for dry in (True, False):
                res = install_capture("cursor", home=h_ro, dry_run=dry)
                assert not res.ok and "grok-companion-roots.json" in (res.error or ""), (dry, res)
                assert not (custom_ro / "hooks" / "tortoise.json").exists(), dry
                up_ro = hook_install.upgrade_install(h_ro / ".cursor", "cursor", dry_run=dry, home=h_ro)
                assert up_ro.refused is not None and "grok-companion-roots.json" in up_ro.refused, (dry, up_ro)
                assert not (custom_ro / "hooks" / "tortoise.json").exists(), dry
        finally:
            os.chmod(h_ro / ".tortoise", 0o755)

    # 1b. Root-proof check: ~/.tortoise is a regular file, so ledger cannot be written.
    h_file = tmp_path / "file-tortoise"
    h_file.mkdir()
    (h_file / ".tortoise").write_text("not a dir", encoding="utf-8")
    custom_file = tmp_path / "custom-file"
    monkeypatch.setenv("HOME", str(h_file))
    monkeypatch.setenv("GROK_HOME", str(custom_file))
    res_file = install_capture("cursor", home=h_file)
    assert not res_file.ok and "is not a directory" in (res_file.error or "") and ".tortoise" in (res_file.error or ""), res_file
    assert not (custom_file / "hooks" / "tortoise.json").exists()
    assert not (h_file / ".cursor").exists()
    assert not custom_file.exists()
    up_file = hook_install.upgrade_install(h_file / ".cursor", "cursor", home=h_file)
    assert up_file.refused is not None and "is not a directory" in up_file.refused and ".tortoise" in up_file.refused, up_file
    assert not (custom_file / "hooks" / "tortoise.json").exists()
    assert not (h_file / ".cursor").exists()
    assert not custom_file.exists()

    # 2. A corrupt ledger refuses removal with an actionable message and leaves
    #    the installed scripts untouched.
    h_bad = tmp_path / "bad-ledger"
    h_bad.mkdir()
    monkeypatch.setenv("HOME", str(h_bad))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_bad).ok
    ledger = h_bad / ".tortoise" / "grok-companion-roots.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{corrupt", encoding="utf-8")
    rm_bad = remove_capture("cursor", home=h_bad, include_inject=True)
    assert not rm_bad.ok and "grok-companion-roots.json" in (rm_bad.error or ""), rm_bad
    assert (h_bad / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()

    # 3. A symlinked ~/.grok with NO registration (dotfiles) must not block
    #    removal of an install that lives under a custom $GROK_HOME; EACCES while
    #    inspecting inside that symlinked root must still refuse.
    h_sym = tmp_path / "symlink-grok"
    h_sym.mkdir()
    outside = tmp_path / "outside-grok"
    outside.mkdir()
    os.symlink(outside, h_sym / ".grok")
    custom2 = tmp_path / "custom-two"
    monkeypatch.setenv("HOME", str(h_sym))
    monkeypatch.setenv("GROK_HOME", str(custom2))
    assert install_capture("cursor", home=h_sym).ok
    assert (custom2 / "hooks" / "tortoise.json").is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)
    import errno as _errno
    sym_comp = h_sym / ".grok" / "hooks" / "tortoise.json"
    real_lstat = os.lstat

    def deny_sym_lstat(path, *args, **kwargs):
        if Path(path) == sym_comp:
            raise PermissionError(_errno.EACCES, "denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", deny_sym_lstat)
    rm_sym_eacces = remove_capture("cursor", home=h_sym, include_inject=True)
    assert not rm_sym_eacces.ok, rm_sym_eacces.actions
    assert (h_sym / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
    monkeypatch.setattr(os, "lstat", real_lstat)

    rm_sym = remove_capture("cursor", home=h_sym, include_inject=True)
    assert rm_sym.ok, rm_sym.error
    assert not (custom2 / "hooks" / "tortoise.json").exists()

    # 3b. A dotfiles symlink resolving to the SAME companion file as the
    #     canonical $GROK_HOME root must not block removal either.
    h_dedupe = tmp_path / "symlink-dedupe"
    h_dedupe.mkdir()
    real_grok = tmp_path / "dotfiles-grok"
    real_grok.mkdir()
    os.symlink(real_grok, h_dedupe / ".grok")
    monkeypatch.setenv("HOME", str(h_dedupe))
    monkeypatch.setenv("GROK_HOME", str(real_grok))
    assert install_capture("cursor", home=h_dedupe).ok
    assert (real_grok / "hooks" / "tortoise.json").is_file()
    dedupe_rm = remove_capture("cursor", home=h_dedupe, include_inject=True)
    assert dedupe_rm.ok, dedupe_rm.error
    assert not (real_grok / "hooks" / "tortoise.json").exists()
    assert not (h_dedupe / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()


def test_grok_companion_refuses_compound_command_across_all_ops(tmp_path, monkeypatch):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    for label, cmds in (
        ("compound", ["/usr/local/bin/audit && {end}"]),
        ("env-prefix", ["FOO=1 {end}"]),
        ("redirect", ["{end}>/dev/null"]),
        ("arith", ["{end} $((1 + $(printf 2)))"]),
        ("canonical-plus-redirect", ["{end}", "{end}>/dev/null"]),
        ("canonical-plus-dot-alias", ["{end}", "{dot_end}"]),
    ):
        home = tmp_path / label
        home.mkdir()
        assert install_capture("cursor", home=home).ok
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        dot_end_script = f"{root}/./hooks/tortoise-session-end.sh"
        start_script = str(root / "hooks" / "tortoise-session-start.sh")
        cursor_before = (root / "hooks.json").read_text(encoding="utf-8")
        raw_grok = json.dumps({
            "hooks": {
                "SessionEnd": [{
                    "hooks": [
                        {
                            "type": "command",
                            "command": fmt.format(end=end_script, dot_end=dot_end_script),
                        }
                        for fmt in cmds
                    ]
                }],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_script}]}],
            }
        })
        gp.write_text(raw_grok, encoding="utf-8")

        findings = hook_install.detect_install(root, "cursor", home=home)
        assert findings != [], (label, "must not report clean")
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None
        assert not install_capture("cursor", home=home).ok
        assert not remove_capture("cursor", home=home).ok
        assert gp.read_text(encoding="utf-8") == raw_grok
        assert (root / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (root / "hooks" / "tortoise-session-end.sh").is_file()

    # Quoted path with apostrophe + space + attached redirect (Bob's Home).
    for q_label, q_cmds in (
        ("bob-quoted-redirect", ["{q_end}>/dev/null"]),
        ("bob-canonical-plus-quoted-redirect", ["{q_end}", "{q_end}>/dev/null"]),
    ):
        b_home = tmp_path / "Bob's Home" / q_label
        b_home.mkdir(parents=True)
        assert install_capture("cursor", home=b_home).ok
        b_root = b_home / ".cursor"
        b_gp = b_home / ".grok" / "hooks" / "tortoise.json"
        b_end = str(b_root / "hooks" / "tortoise-session-end.sh")
        b_start = shlex.quote(str(b_root / "hooks" / "tortoise-session-start.sh"))
        b_raw = json.dumps({
            "hooks": {
                "SessionEnd": [{
                    "hooks": [
                        {"type": "command", "command": fmt.format(q_end=shlex.quote(b_end))}
                        for fmt in q_cmds
                    ]
                }],
                "SessionStart": [{"hooks": [{"type": "command", "command": b_start}]}],
            }
        })
        b_gp.write_text(b_raw, encoding="utf-8")
        b_findings = hook_install.detect_install(b_root, "cursor", home=b_home)
        assert b_findings != [], (q_label, "must not report clean")
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in b_findings
        ), (q_label, b_findings)
        assert hook_install.upgrade_install(b_root, "cursor", home=b_home).refused is not None
        assert not install_capture("cursor", home=b_home).ok
        assert not remove_capture("cursor", home=b_home).ok
        assert b_gp.read_text(encoding="utf-8") == b_raw


def test_grok_companion_in_root_script_symlink_preserves_target_handler(tmp_path, monkeypatch):
    """Resolving a symlinked script leaf must never transfer ownership of its target."""
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    home = tmp_path / "leaf-sym"
    home.mkdir()
    assert install_capture("cursor", home=home).ok
    root = home / ".cursor"
    hooks_dir = root / "hooks"
    end_link = hooks_dir / "tortoise-session-end.sh"
    audit = hooks_dir / "audit.sh"
    audit.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    audit.chmod(0o755)
    end_link.unlink()
    end_link.symlink_to(audit)

    layout = hook_install.get_layout("cursor")
    end_spec = next(s for s in layout.scripts if s.name == "tortoise-session-end.sh")
    expected_cmd = hook_install._companion_spec_command(layout, end_spec, root)
    assert hook_install._classify_companion_handler_command(
        str(audit), expected_cmd, end_spec, layout, root,
    ) == "foreign"

    gp = home / ".grok" / "hooks" / "tortoise.json"
    start_cmd = str(hooks_dir / "tortoise-session-start.sh")
    gp.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [
                {"type": "command", "command": str(audit)},
                {"type": "command", "command": expected_cmd},
            ]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_cmd}]}],
        }
    }), encoding="utf-8")

    # detect_install emits zero companion findings (audit.sh is foreign, not a
    # duplicate/compound reference to tortoise-session-end.sh); merge preserves
    # audit.sh untouched; remove_capture deletes only tortoise-session-end.sh.
    findings = hook_install.detect_install(root, "cursor", home=home)
    assert not any(f.source == "companion" for f in findings), findings

    doc = json.loads(gp.read_text(encoding="utf-8"))
    hook_install._merge_companion_settings(layout, doc, [], root, gp)
    assert any(h.get("command") == str(audit) for h in doc["hooks"]["SessionEnd"][0]["hooks"]), doc
    assert len(doc["hooks"]["SessionEnd"][0]["hooks"]) == 2, doc

    assert remove_capture("cursor", home=home, include_inject=True).ok
    assert gp.is_file()
    after_rm = json.loads(gp.read_text(encoding="utf-8"))
    assert after_rm == {
        "hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": str(audit)}]}]}
    }, after_rm


def test_grok_companion_preserves_workspace_claude_project_dir_command(tmp_path, monkeypatch):
    """Workspace-owned ``$CLAUDE_PROJECT_DIR/hooks/...`` commands are foreign to
    Grok Build's user-level ``tortoise.json`` and survive install, upgrade, and remove."""
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    home = tmp_path / "ws-home"
    home.mkdir()
    root = home / ".cursor"
    gp = home / ".grok" / "hooks" / "tortoise.json"
    gp.parent.mkdir(parents=True)
    ws_cmd = "$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh"
    gp.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": ws_cmd}]}],
            "Stop": [{"hooks": [{"type": "command", "command": ws_cmd}]}],
        }
    }), encoding="utf-8")

    initial = hook_install.detect_install(root, "cursor", home=home)
    assert any(f.kind == "missing-hook-entry" for f in initial), initial
    assert not any(f.kind == "settings-unreadable-entry" for f in initial), initial

    inst = install_capture("cursor", home=home)
    assert inst.ok, inst.error
    after_inst = json.loads(gp.read_text(encoding="utf-8"))
    assert after_inst["hooks"]["SessionEnd"][0] == {
        "hooks": [{"type": "command", "command": ws_cmd}]
    }, after_inst
    assert after_inst["hooks"]["Stop"] == [
        {"hooks": [{"type": "command", "command": ws_cmd}]}
    ], after_inst
    assert len(after_inst["hooks"]["SessionEnd"]) == 2

    assert hook_install.detect_install(root, "cursor", home=home) == []
    up = hook_install.upgrade_install(root, "cursor", home=home)
    assert up.ok, up.refused
    after_up = json.loads(gp.read_text(encoding="utf-8"))
    assert after_up["hooks"]["SessionEnd"][0] == {
        "hooks": [{"type": "command", "command": ws_cmd}]
    }, after_up
    assert after_up["hooks"]["Stop"] == [
        {"hooks": [{"type": "command", "command": ws_cmd}]}
    ], after_up

    rem = remove_capture("cursor", home=home, include_inject=True)
    assert rem.ok, rem.error
    assert gp.is_file()
    after_rm = json.loads(gp.read_text(encoding="utf-8"))
    assert after_rm == {
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": ws_cmd}]}],
            "Stop": [{"hooks": [{"type": "command", "command": ws_cmd}]}],
        }
    }, after_rm


def test_grok_companion_symlinked_default_home_succeeds_while_symlinked_grok_refused(
    tmp_path, monkeypatch
):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    link_home = tmp_path / "link_home"
    link_home.symlink_to(real_home)

    inst = install_capture("cursor", home=link_home)
    assert inst.ok, inst.error
    assert (real_home / ".grok" / "hooks" / "tortoise.json").is_file()
    assert hook_install.detect_install(link_home / ".cursor", "cursor", home=link_home) == []
    assert hook_install.detect_install(link_home / ".cursor", "cursor") == []
    assert hook_install.upgrade_install(link_home / ".cursor", "cursor", home=link_home).ok
    assert remove_capture("cursor", home=link_home, include_inject=True).ok
    assert not (real_home / ".grok" / "hooks" / "tortoise.json").exists()

    # A symlinked .grok directory itself must still be refused.
    import shutil
    shutil.rmtree(real_home / ".grok")
    outside = tmp_path / "outside_grok"
    outside.mkdir()
    (real_home / ".grok").symlink_to(outside)
    refused = install_capture("cursor", home=link_home)
    assert not refused.ok, refused.actions


def test_grok_companion_refuses_dollar_env_var_script_path(tmp_path, monkeypatch):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    for dirname in ("alice$UNSET", "alice${UNSET}", "alice$$", "alice$名"):
        home = tmp_path / dirname
        home.mkdir()
        inst = install_capture("cursor", home=home)
        assert not inst.ok and "'$'" in (inst.error or ""), (dirname, inst)
        assert not (home / ".cursor").exists(), (dirname, "wrote .cursor")
        assert not (home / ".grok").exists(), (dirname, "wrote .grok")

        findings = hook_install.detect_install(home / ".cursor", "cursor", home=home)
        assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in findings), (
            dirname, findings,
        )
        up = hook_install.upgrade_install(home / ".cursor", "cursor", home=home)
        assert up.refused is not None and any(
            "'$'" in f.detail for f in up.findings_before
        ), (dirname, up)

        # Removal refuses without deleting scripts when tortoise.json is present.
        (home / ".cursor" / "hooks").mkdir(parents=True)
        script = home / ".cursor" / "hooks" / "tortoise-session-end.sh"
        script.write_text("#!/usr/bin/env bash\n# tortoise-hook-version: 13\n", encoding="utf-8")
        (home / ".cursor" / "hooks.json").write_text('{"version": 1, "hooks": {}}', encoding="utf-8")
        gp = home / ".grok" / "hooks" / "tortoise.json"
        gp.parent.mkdir(parents=True)
        gp.write_text('{"hooks": {}}', encoding="utf-8")
        rm = remove_capture("cursor", home=home)
        assert not rm.ok and "'$'" in (rm.error or ""), (dirname, rm)
        assert script.is_file()


def test_grok_companion_remove_preflight_atomic_on_unwritable_grok_dir(tmp_path, monkeypatch):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)
    if os.geteuid() != 0:
        home = tmp_path / "ro"
        home.mkdir()
        assert install_capture("cursor", home=home).ok
        grok_dir = home / ".grok" / "hooks"
        cursor_hooks = home / ".cursor" / "hooks.json"
        cursor_before = cursor_hooks.read_text(encoding="utf-8")
        grok_dir.chmod(0o555)
        try:
            dry = remove_capture("cursor", home=home, dry_run=True)
            assert not dry.ok, dry.actions
            res = remove_capture("cursor", home=home)
            assert not res.ok, res.actions
            assert cursor_hooks.read_text(encoding="utf-8") == cursor_before
            assert (home / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
        finally:
            grok_dir.chmod(0o755)

    # Unexpected failure on the companion unlink preserves already-completed actions.
    home_err = tmp_path / "err"
    home_err.mkdir()
    assert install_capture("cursor", home=home_err).ok
    grok_err = home_err / ".grok" / "hooks" / "tortoise.json"
    real_unlink = Path.unlink

    def boom_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == grok_err:
            raise OSError("simulated")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", boom_unlink)
    res_err = remove_capture("cursor", home=home_err, include_inject=True)
    assert not res_err.ok
    assert "simulated" in (res_err.error or "")
    assert any("hooks.json" in a for a in res_err.actions), res_err.actions


def test_grok_companion_cli_accounting(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    env.pop("GROK_HOME", None)

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "tortoise", *args],
            env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
        )

    # No-op `record off` names tortoise.json.
    r_off = run_cli("record", "off", "--harness", "cursor")
    assert r_off.returncode == 0, r_off.stdout + r_off.stderr
    assert "tortoise.json" in r_off.stdout, r_off.stdout

    # `install cursor` announces tortoise.json and creates it.
    r_inst = run_cli("install", "cursor")
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    assert "tortoise.json" in r_inst.stdout, r_inst.stdout
    assert (home / ".grok" / "hooks" / "tortoise.json").is_file()

    # `install cursor --uninstall` names tortoise.json.
    r_un = run_cli("install", "cursor", "--uninstall")
    assert r_un.returncode == 0, r_un.stdout + r_un.stderr
    assert "tortoise.json" in r_un.stdout, r_un.stdout


def test_grok_companion_handler_env_expansion_and_source_dir_relative_paths(
    tmp_path, monkeypatch
):
    from tortoise.capture_install import remove_capture

    monkeypatch.delenv("GROK_HOME", raising=False)

    # Handler-level env expansion referencing our script is refused as ambiguous
    # across all 4 ops without mutating .cursor/ or deleting scripts.
    for label, cmd_tmpl, env_spec in (
        ("env-bare", "$MY_HOOK", lambda _h, _r, end: {"MY_HOOK": end}),
        ("env-braced-dir", "${MY_DIR}/tortoise-session-end.sh", lambda _h, r, _end: {"MY_DIR": str(r / "hooks")}),
        ("env-modifier-default", "${MY_HOOK:-/bin/false}", lambda _h, _r, end: {"MY_HOOK": end}),
        ("env-two-pass", "$OUTER", lambda _h, _r, end: {"OUTER": "$INNER", "INNER": end}),
        ("env-rel", "$REL", lambda _h, _r, _end: {"REL": "../../.cursor/hooks/tortoise-session-end.sh"}),
    ):
        home = tmp_path / label
        home.mkdir()
        assert install_capture("cursor", home=home).ok
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        start_script = str(root / "hooks" / "tortoise-session-start.sh")
        cursor_before = (root / "hooks.json").read_text(encoding="utf-8")
        raw_grok = json.dumps({
            "hooks": {
                "SessionEnd": [{
                    "hooks": [{
                        "type": "command",
                        "command": cmd_tmpl,
                        "env": env_spec(home, root, end_script),
                    }]
                }],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_script}]}],
            }
        })
        gp.write_text(raw_grok, encoding="utf-8")
        findings = hook_install.detect_install(root, "cursor", home=home)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None
        assert not install_capture("cursor", home=home).ok
        assert not remove_capture("cursor", home=home).ok
        assert gp.read_text(encoding="utf-8") == raw_grok
        assert (root / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (root / "hooks" / "tortoise-session-end.sh").is_file()

    # Non-matching env overrides (HOME / reserved CLAUDE_PROJECT_DIR) stay foreign
    # and are preserved untouched across detect, install, upgrade, and remove.
    for label, cmd, env_spec in (
        ("foreign-dollar-home", "$HOME/.cursor/hooks/tortoise-session-end.sh", lambda _r: {"HOME": "/other/user"}),
        ("foreign-tilde-home", "~/.cursor/hooks/tortoise-session-end.sh", lambda _r: {"HOME": "/other/user"}),
        ("foreign-reserved-cpd", "$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh", lambda r: {"CLAUDE_PROJECT_DIR": str(r)}),
    ):
        home = tmp_path / label
        home.mkdir()
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        gp.parent.mkdir(parents=True)
        foreign_handler = {"type": "command", "command": cmd, "env": env_spec(root)}
        gp.write_text(json.dumps({
            "hooks": {"SessionEnd": [{"hooks": [foreign_handler]}]}
        }), encoding="utf-8")
        initial = hook_install.detect_install(root, "cursor", home=home)
        assert any(f.kind == "missing-hook-entry" for f in initial), (label, initial)
        assert not any(f.kind == "settings-unreadable-entry" for f in initial), (label, initial)
        assert install_capture("cursor", home=home).ok
        after_inst = json.loads(gp.read_text(encoding="utf-8"))
        assert after_inst["hooks"]["SessionEnd"][0] == {"hooks": [foreign_handler]}, (label, after_inst)
        assert len(after_inst["hooks"]["SessionEnd"]) == 2
        assert hook_install.detect_install(root, "cursor", home=home) == []
        assert hook_install.upgrade_install(root, "cursor", home=home).ok
        after_up = json.loads(gp.read_text(encoding="utf-8"))
        assert after_up["hooks"]["SessionEnd"][0] == {"hooks": [foreign_handler]}, (label, after_up)
        assert remove_capture("cursor", home=home, include_inject=True).ok
        assert json.loads(gp.read_text(encoding="utf-8")) == {
            "hooks": {"SessionEnd": [{"hooks": [foreign_handler]}]}
        }

    # source_dir-relative "hooks/tortoise-session-end.sh" resolves to
    # $GROK_HOME/hooks/hooks/tortoise-session-end.sh (NOT ~/.cursor/hooks/...),
    # so it is foreign and preserved untouched.
    h_local = tmp_path / "source-dir-foreign-local"
    h_local.mkdir()
    r_local = h_local / ".cursor"
    gp_local = h_local / ".grok" / "hooks" / "tortoise.json"
    local_script = h_local / ".grok" / "hooks" / "hooks" / "tortoise-session-end.sh"
    local_script.parent.mkdir(parents=True)
    local_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    local_script.chmod(0o755)
    local_handler = {"type": "command", "command": "hooks/tortoise-session-end.sh"}
    gp_local.write_text(json.dumps({
        "hooks": {"SessionEnd": [{"hooks": [local_handler]}]}
    }), encoding="utf-8")
    local_findings = hook_install.detect_install(r_local, "cursor", home=h_local)
    assert any(f.kind == "missing-hook-entry" for f in local_findings), local_findings
    assert not any(f.kind == "settings-stale-command" for f in local_findings), local_findings
    assert install_capture("cursor", home=h_local).ok
    after_local = json.loads(gp_local.read_text(encoding="utf-8"))
    assert after_local["hooks"]["SessionEnd"][0] == {"hooks": [local_handler]}, after_local
    assert len(after_local["hooks"]["SessionEnd"]) == 2
    assert hook_install.detect_install(r_local, "cursor", home=h_local) == []
    assert hook_install.upgrade_install(r_local, "cursor", home=h_local).ok
    assert remove_capture("cursor", home=h_local, include_inject=True).ok
    assert json.loads(gp_local.read_text(encoding="utf-8")) == {
        "hooks": {"SessionEnd": [{"hooks": [local_handler]}]}
    }

    # Canonical source_dir-relative "../../.cursor/hooks/tortoise-session-end.sh"
    # resolves to our script: detect reports settings-stale-command, install/upgrade
    # repair in place without duplicating, and remove deletes cleanly.
    for repair in ("upgrade", "install"):
        h_rel = tmp_path / f"source-dir-own-{repair}"
        h_rel.mkdir()
        assert install_capture("cursor", home=h_rel).ok
        r_rel = h_rel / ".cursor"
        gp_rel = h_rel / ".grok" / "hooks" / "tortoise.json"
        end_rel = str(r_rel / "hooks" / "tortoise-session-end.sh")
        start_rel = str(r_rel / "hooks" / "tortoise-session-start.sh")
        gp_rel.write_text(json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": "../../.cursor/hooks/tortoise-session-end.sh"}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_rel}]}],
            }
        }), encoding="utf-8")
        rel_findings = hook_install.detect_install(r_rel, "cursor", home=h_rel)
        assert any(f.kind == "settings-stale-command" and f.event == "SessionEnd" for f in rel_findings), (
            repair, rel_findings,
        )
        if repair == "upgrade":
            assert hook_install.upgrade_install(r_rel, "cursor", home=h_rel).ok
        else:
            assert install_capture("cursor", home=h_rel).ok
        repaired_rel = json.loads(gp_rel.read_text(encoding="utf-8"))
        assert repaired_rel["hooks"]["SessionEnd"] == [
            {"hooks": [{"type": "command", "command": end_rel}]}
        ], (repair, repaired_rel)
        assert hook_install.detect_install(r_rel, "cursor", home=h_rel) == []
        assert remove_capture("cursor", home=h_rel, include_inject=True).ok
        assert not gp_rel.exists()

    # Direct remove of canonical source_dir-relative entry leaves no dangling ref.
    h_rel_rm = tmp_path / "source-dir-own-remove"
    h_rel_rm.mkdir()
    assert install_capture("cursor", home=h_rel_rm).ok
    r_rel_rm = h_rel_rm / ".cursor"
    gp_rel_rm = h_rel_rm / ".grok" / "hooks" / "tortoise.json"
    gp_rel_rm.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": "../../.cursor/hooks/tortoise-session-end.sh"}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": str(r_rel_rm / "hooks" / "tortoise-session-start.sh")}]}],
        }
    }), encoding="utf-8")
    assert remove_capture("cursor", home=h_rel_rm, include_inject=True).ok
    assert not gp_rel_rm.exists()

    # Non-canonical and redirected source_dir-relative commands are refused as ambiguous.
    for rel_label, rel_cmd in (
        ("rel-noncanon", "./../../.cursor/hooks/tortoise-session-end.sh"),
        ("rel-redirect", "../../.cursor/hooks/tortoise-session-end.sh >/dev/null"),
    ):
        h_amb = tmp_path / rel_label
        h_amb.mkdir()
        assert install_capture("cursor", home=h_amb).ok
        r_amb = h_amb / ".cursor"
        gp_amb = h_amb / ".grok" / "hooks" / "tortoise.json"
        cursor_before_amb = (r_amb / "hooks.json").read_text(encoding="utf-8")
        raw_amb = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": rel_cmd}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": str(r_amb / "hooks" / "tortoise-session-start.sh")}]}],
            }
        })
        gp_amb.write_text(raw_amb, encoding="utf-8")
        amb_findings = hook_install.detect_install(r_amb, "cursor", home=h_amb)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in amb_findings
        ), (rel_label, amb_findings)
        assert hook_install.upgrade_install(r_amb, "cursor", home=h_amb).refused is not None
        assert not install_capture("cursor", home=h_amb).ok
        assert not remove_capture("cursor", home=h_amb).ok
        assert gp_amb.read_text(encoding="utf-8") == raw_amb
        assert (r_amb / "hooks.json").read_text(encoding="utf-8") == cursor_before_amb
        assert (r_amb / "hooks" / "tortoise-session-end.sh").is_file()

    # Symlinked subdir inside source_dir: "jump/../../.cursor/hooks/..." follows
    # POSIX resolution (NOT lexical normpath), so it stays foreign and preserved.
    h_jump = tmp_path / "source-dir-symlink-jump"
    h_jump.mkdir()
    r_jump = h_jump / ".cursor"
    gp_jump = h_jump / ".grok" / "hooks" / "tortoise.json"
    gp_jump.parent.mkdir(parents=True)
    deep_target = tmp_path / "a" / "b" / "c"
    deep_target.mkdir(parents=True)
    (gp_jump.parent / "jump").symlink_to(deep_target)
    jump_handler = {"type": "command", "command": "jump/../../.cursor/hooks/tortoise-session-end.sh"}
    gp_jump.write_text(json.dumps({
        "hooks": {"SessionEnd": [{"hooks": [jump_handler]}]}
    }), encoding="utf-8")
    jump_findings = hook_install.detect_install(r_jump, "cursor", home=h_jump)
    assert any(f.kind == "missing-hook-entry" for f in jump_findings), jump_findings
    assert not any(f.kind == "settings-unreadable-entry" for f in jump_findings), jump_findings
    assert install_capture("cursor", home=h_jump).ok
    after_jump = json.loads(gp_jump.read_text(encoding="utf-8"))
    assert after_jump["hooks"]["SessionEnd"][0] == {"hooks": [jump_handler]}, after_jump
    assert len(after_jump["hooks"]["SessionEnd"]) == 2
    assert remove_capture("cursor", home=h_jump, include_inject=True).ok
    assert json.loads(gp_jump.read_text(encoding="utf-8")) == {
        "hooks": {"SessionEnd": [{"hooks": [jump_handler]}]}
    }

    # Cross-event references under Stop refuse install_capture BEFORE writing .cursor/.
    for stop_label, stop_cmd_fn in (
        ("install-stop-bare", lambda r: str(r / "hooks" / "tortoise-session-end.sh")),
        ("install-stop-rel", lambda _r: "../../.cursor/hooks/tortoise-session-end.sh"),
    ):
        h_stop = tmp_path / stop_label
        h_stop.mkdir()
        r_stop = h_stop / ".cursor"
        gp_stop = h_stop / ".grok" / "hooks" / "tortoise.json"
        gp_stop.parent.mkdir(parents=True)
        raw_stop = json.dumps({
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": stop_cmd_fn(r_stop)}]}],
            }
        })
        gp_stop.write_text(raw_stop, encoding="utf-8")
        inst_stop = install_capture("cursor", home=h_stop)
        assert not inst_stop.ok, (stop_label, inst_stop.actions)
        assert not r_stop.exists(), (stop_label, "wrote .cursor on cross-event ref")
        assert gp_stop.read_text(encoding="utf-8") == raw_stop

    # NUL byte in handler["env"] value is refused across all 4 ops without leaking value.
    h_nenv = tmp_path / "nul-env-value"
    h_nenv.mkdir()
    assert install_capture("cursor", home=h_nenv).ok
    r_nenv = h_nenv / ".cursor"
    gp_nenv = h_nenv / ".grok" / "hooks" / "tortoise.json"
    nul_val = "/tmp/a\u0000b-dummy"
    cursor_before_nenv = (r_nenv / "hooks.json").read_text(encoding="utf-8")
    gp_nenv.write_text(json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{
                "type": "command",
                "command": "/bin/true",
                "env": {"MY_HOOK": nul_val},
            }]}]
        }
    }), encoding="utf-8")
    nenv_findings = hook_install.detect_install(r_nenv, "cursor", home=h_nenv)
    assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in nenv_findings), nenv_findings
    nenv_up = hook_install.upgrade_install(r_nenv, "cursor", home=h_nenv)
    assert nenv_up.refused is not None
    nenv_inst = install_capture("cursor", home=h_nenv)
    assert not nenv_inst.ok
    nenv_rm = remove_capture("cursor", home=h_nenv)
    assert not nenv_rm.ok
    assert (r_nenv / "hooks.json").read_text(encoding="utf-8") == cursor_before_nenv
    assert (r_nenv / "hooks" / "tortoise-session-end.sh").is_file()
    nenv_diag = " ".join([
        *(f.detail for f in nenv_findings),
        nenv_up.refused or "",
        nenv_inst.error or "",
        nenv_rm.error or "",
    ])
    assert "b-dummy" not in nenv_diag and "MY_HOOK" not in nenv_diag, nenv_diag


def test_grok_companion_round8_symlink_dir_shell_modifiers_process_env_and_case(
    tmp_path, monkeypatch
):
    from tortoise.capture_install import remove_capture

    # Finding #1 (P1): symlinked ~/.cursor -> ~/dotfiles/.cursor with custom
    # $GROK_HOME keeps the real home-scoped identity for --dir ~/.cursor.
    h_sym = tmp_path / "r8-sym-dir-home"
    dotfiles_cur = h_sym / "dotfiles" / ".cursor"
    dotfiles_cur.mkdir(parents=True)
    (h_sym / ".cursor").symlink_to(dotfiles_cur)
    custom_grok = tmp_path / "r8-custom-grok"
    monkeypatch.setenv("HOME", str(h_sym))
    monkeypatch.setenv("GROK_HOME", str(custom_grok))
    layout = hook_install.get_layout("cursor")
    resolved_explicit = hook_install.explicit_dir_root(layout, h_sym / ".cursor")
    assert resolved_explicit == h_sym / ".cursor", resolved_explicit
    env_cli = {
        **os.environ,
        "HOME": str(h_sym),
        "GROK_HOME": str(custom_grok),
        "TORTOISE_DB_URI": "",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    r_up = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade", "--harness", "cursor", "--dir", str(h_sym / ".cursor")],
        env=env_cli, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert r_up.returncode == 0, r_up.stdout + r_up.stderr
    assert (custom_grok / "hooks" / "tortoise.json").is_file()
    assert not (h_sym / "dotfiles" / ".grok").exists()
    r_st_dir = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "status", "--harness", "cursor", "--dir", str(h_sym / ".cursor")],
        env=env_cli, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert r_st_dir.returncode == 0, r_st_dir.stdout + r_st_dir.stderr
    r_st_ord = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "status", "--harness", "cursor"],
        env=env_cli, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert r_st_ord.returncode == 0, r_st_ord.stdout + r_st_ord.stderr
    assert hook_install.detect_install(resolved_explicit, "cursor") == []
    monkeypatch.delenv("GROK_HOME", raising=False)
    rm_sym = remove_capture("cursor", home=h_sym, include_inject=True)
    assert rm_sym.ok, rm_sym.error
    assert not (custom_grok / "hooks" / "tortoise.json").exists()

    # Finding #2 (P2): nested shell modifiers and suffix removal under Stop and
    # SessionEnd are caught across detect, install, upgrade, and remove.
    for label, ev_name, cmd_fn, env_fn in (
        (
            "mod-nested-bare",
            "Stop",
            lambda _r: "${HOOK:-$FALLBACK}",
            lambda end, _r: {"HOOK": "", "FALLBACK": end},
        ),
        (
            "mod-nested-braced",
            "Stop",
            lambda _r: "${HOOK:-${FALLBACK}}",
            lambda end, _r: {"HOOK": "", "FALLBACK": end},
        ),
        (
            "mod-unset-nested",
            "SessionEnd",
            lambda _r: "${UNSET_VAR:-$FALLBACK}",
            lambda end, _r: {"FALLBACK": end},
        ),
        (
            "mod-suffix-strip",
            "Stop",
            lambda _r: "${HOOK%/}/tortoise-session-end.sh",
            lambda _end, r: {"HOOK": str(r / "hooks") + "/"},
        ),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        start_script = str(root / "hooks" / "tortoise-session-start.sh")
        cursor_before = (root / "hooks.json").read_text(encoding="utf-8")
        doc: dict = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": start_script}]}],
            }
        }
        handler = {"type": "command", "command": cmd_fn(root), "env": env_fn(end_script, root)}
        if ev_name == "Stop":
            doc["hooks"]["SessionEnd"] = [{"hooks": [{"type": "command", "command": end_script}]}]
            doc["hooks"]["Stop"] = [{"hooks": [handler]}]
        else:
            doc["hooks"]["SessionEnd"] = [{"hooks": [handler]}]
        raw_doc = json.dumps(doc)
        gp.write_text(raw_doc, encoding="utf-8")
        findings = hook_install.detect_install(root, "cursor", home=home)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None, label
        assert not install_capture("cursor", home=home).ok, label
        assert not remove_capture("cursor", home=home).ok, label
        assert gp.read_text(encoding="utf-8") == raw_doc
        assert (root / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (root / "hooks" / "tortoise-session-end.sh").is_file()

    # Direct balanced-brace check: nested ${HOOK:-${FALLBACK}} must resolve
    # cleanly without leaving a stray trailing brace for the fallback guard.
    assert (
        hook_install._expand_grok_shell_env(
            "${HOOK:-${FALLBACK}}", {"HOOK": "", "FALLBACK": "/opt/hook.sh"},
        )
        == "/opt/hook.sh"
    )

    # Finding #3 (P2): process env vars and physical $HOME/~/ symlink aliases.
    h_penv = tmp_path / "r8-proc-env"
    h_penv.mkdir()
    monkeypatch.setenv("HOME", str(h_penv))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_penv).ok
    r_penv = h_penv / ".cursor"
    gp_penv = h_penv / ".grok" / "hooks" / "tortoise.json"
    end_penv = str(r_penv / "hooks" / "tortoise-session-end.sh")
    start_penv = str(r_penv / "hooks" / "tortoise-session-start.sh")
    monkeypatch.setenv("MY_SCRIPT", end_penv)
    raw_penv = json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [
                {"type": "command", "command": end_penv},
                {"type": "command", "command": "$MY_SCRIPT"},
            ]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_penv}]}],
        }
    })
    gp_penv.write_text(raw_penv, encoding="utf-8")
    penv_findings = hook_install.detect_install(r_penv, "cursor", home=h_penv)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
        for f in penv_findings
    ), penv_findings
    assert hook_install.upgrade_install(r_penv, "cursor", home=h_penv).refused is not None
    assert not install_capture("cursor", home=h_penv).ok
    assert not remove_capture("cursor", home=h_penv).ok
    assert gp_penv.read_text(encoding="utf-8") == raw_penv
    monkeypatch.delenv("MY_SCRIPT", raising=False)

    for alias_label, alias_cmd in (
        ("r8-home-alias-dollar", "$HOME/link/../hooks/tortoise-session-end.sh"),
        ("r8-home-alias-tilde", "~/link/../hooks/tortoise-session-end.sh"),
    ):
        h_al = tmp_path / alias_label
        h_al.mkdir()
        monkeypatch.setenv("HOME", str(h_al))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_al).ok
        r_al = h_al / ".cursor"
        (h_al / "link").symlink_to(r_al / "hooks")
        gp_al = h_al / ".grok" / "hooks" / "tortoise.json"
        raw_al = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": alias_cmd}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": str(r_al / "hooks" / "tortoise-session-start.sh")}]}],
            }
        })
        gp_al.write_text(raw_al, encoding="utf-8")
        al_findings = hook_install.detect_install(r_al, "cursor", home=h_al)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in al_findings
        ), (alias_label, al_findings)
        assert hook_install.upgrade_install(r_al, "cursor", home=h_al).refused is not None, alias_label
        assert not install_capture("cursor", home=h_al).ok, alias_label
        assert not remove_capture("cursor", home=h_al).ok, alias_label
        assert gp_al.read_text(encoding="utf-8") == raw_al

    # Finding #5 (P2): case-insensitive filesystem spellings reference our script
    # while distinct-basename symlink targets stay foreign.
    if hook_install._is_case_insensitive_fs(tmp_path):
        for ci_label, ci_cmd_fn in (
            ("r8-ci-abs", lambda r: str(r / "hooks" / "TORTOISE-SESSION-END.SH")),
            ("r8-ci-rel", lambda _r: "../../.cursor/hooks/TORTOISE-SESSION-END.SH"),
        ):
            h_ci = tmp_path / ci_label
            h_ci.mkdir()
            monkeypatch.setenv("HOME", str(h_ci))
            monkeypatch.delenv("GROK_HOME", raising=False)
            assert install_capture("cursor", home=h_ci).ok
            r_ci = h_ci / ".cursor"
            gp_ci = h_ci / ".grok" / "hooks" / "tortoise.json"
            end_ci = str(r_ci / "hooks" / "tortoise-session-end.sh")
            raw_ci = json.dumps({
                "hooks": {
                    "SessionEnd": [{"hooks": [{"type": "command", "command": end_ci}]}],
                    "SessionStart": [{"hooks": [{"type": "command", "command": str(r_ci / "hooks" / "tortoise-session-start.sh")}]}],
                    "Stop": [{"hooks": [{"type": "command", "command": ci_cmd_fn(r_ci)}]}],
                }
            })
            gp_ci.write_text(raw_ci, encoding="utf-8")
            ci_findings = hook_install.detect_install(r_ci, "cursor", home=h_ci)
            assert any(
                f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
                for f in ci_findings
            ), (ci_label, ci_findings)
            assert hook_install.upgrade_install(r_ci, "cursor", home=h_ci).refused is not None, ci_label
            assert not install_capture("cursor", home=h_ci).ok, ci_label
            assert not remove_capture("cursor", home=h_ci).ok, ci_label
            assert (r_ci / "hooks" / "tortoise-session-end.sh").is_file()
            assert gp_ci.read_text(encoding="utf-8") == raw_ci

        h_cisym = tmp_path / "r8-ci-leaf-sym"
        h_cisym.mkdir()
        monkeypatch.setenv("HOME", str(h_cisym))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_cisym).ok
        r_cisym = h_cisym / ".cursor"
        end_link = r_cisym / "hooks" / "tortoise-session-end.sh"
        audit = r_cisym / "hooks" / "audit.sh"
        audit.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        audit.chmod(0o755)
        end_link.unlink()
        end_link.symlink_to(audit)
        end_spec = next(s for s in layout.scripts if s.name == "tortoise-session-end.sh")
        expected_ci = hook_install._companion_spec_command(layout, end_spec, r_cisym)
        assert hook_install._classify_companion_handler_command(
            str(r_cisym / "hooks" / "AUDIT.SH"), expected_ci, end_spec, layout, r_cisym,
        ) == "foreign"


def test_grok_companion_round9_discoverability_modifiers_symlink_ledger_and_nonexistent_home(
    tmp_path, monkeypatch
):
    from tortoise.capture_install import remove_capture

    # Finding #1 (P1): case-insensitive TORTOISE.JSON dirent and non-listable 0311 dir.
    if hook_install._is_case_insensitive_fs(tmp_path):
        h_case = tmp_path / "r9-case-filename"
        h_case.mkdir()
        monkeypatch.setenv("HOME", str(h_case))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_case).ok
        grok_dir = h_case / ".grok" / "hooks"
        gp_case = grok_dir / "tortoise.json"
        upper_path = grok_dir / "TORTOISE.JSON"
        os.rename(gp_case, upper_path)
        assert "TORTOISE.JSON" in os.listdir(grok_dir)
        case_findings = hook_install.detect_install(h_case / ".cursor", "cursor", home=h_case)
        assert any(f.kind == "settings-case-mismatch" and f.blocking for f in case_findings), case_findings
        re_inst = install_capture("cursor", home=h_case)
        assert re_inst.ok and re_inst.changed is True, re_inst
        assert "tortoise.json" in os.listdir(grok_dir), os.listdir(grok_dir)
        assert hook_install.detect_install(h_case / ".cursor", "cursor", home=h_case) == []
        os.rename(gp_case, upper_path)
        up_case = hook_install.upgrade_install(h_case / ".cursor", "cursor", home=h_case)
        assert up_case.ok and up_case.changed is True, up_case
        assert "tortoise.json" in os.listdir(grok_dir), os.listdir(grok_dir)
        assert hook_install.detect_install(h_case / ".cursor", "cursor", home=h_case) == []

    if os.geteuid() != 0:
        h_0311 = tmp_path / "r9-mode-0311"
        h_0311.mkdir()
        monkeypatch.setenv("HOME", str(h_0311))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_0311).ok
        grok_0311 = h_0311 / ".grok" / "hooks"
        grok_0311.chmod(0o311)
        try:
            f_0311 = hook_install.detect_install(h_0311 / ".cursor", "cursor", home=h_0311)
            assert any(
                f.kind == "unreadable-settings" and f.blocking and hook_install.is_manual_fix(f.kind)
                for f in f_0311
            ), f_0311
            assert not install_capture("cursor", home=h_0311).ok
            assert hook_install.upgrade_install(h_0311 / ".cursor", "cursor", home=h_0311).refused is not None
            assert not remove_capture("cursor", home=h_0311).ok
            assert (h_0311 / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
        finally:
            grok_0311.chmod(0o755)

    # Finding #2 (P2): runner-reserved env vars are non-empty at runtime.
    h_res = tmp_path / "r9-runtime-reserved"
    h_res.mkdir()
    monkeypatch.setenv("HOME", str(h_res))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_res).ok
    r_res = h_res / ".cursor"
    gp_res = h_res / ".grok" / "hooks" / "tortoise.json"
    end_res = str(r_res / "hooks" / "tortoise-session-end.sh")
    start_res = str(r_res / "hooks" / "tortoise-session-start.sh")
    raw_res = json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": end_res}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_res}]}],
            "Stop": [{"hooks": [{
                "type": "command",
                "command": "${GROK_HOOK_EVENT:+$END}",
                "env": {"END": end_res},
            }]}],
        }
    })
    gp_res.write_text(raw_res, encoding="utf-8")
    res_findings = hook_install.detect_install(r_res, "cursor", home=h_res)
    assert any(f.kind == "settings-unreadable-entry" and f.blocking for f in res_findings), res_findings
    assert hook_install.upgrade_install(r_res, "cursor", home=h_res).refused is not None
    assert not install_capture("cursor", home=h_res).ok
    assert not remove_capture("cursor", home=h_res).ok
    assert (r_res / "hooks" / "tortoise-session-end.sh").is_file()
    assert gp_res.read_text(encoding="utf-8") == raw_res

    # Reserved CLAUDE_PROJECT_DIR fallback does not falsely claim $END.
    layout = hook_install.get_layout("cursor")
    end_spec = next(s for s in layout.scripts if s.name == "tortoise-session-end.sh")
    expected_res = hook_install._companion_spec_command(layout, end_spec, r_res)
    assert hook_install._classify_companion_handler_command(
        "${CLAUDE_PROJECT_DIR:-$END}",
        expected_res,
        end_spec,
        layout,
        r_res,
        handler_env={"END": end_res},
        source_dir=gp_res.parent,
    ) == "foreign"

    # Finding #3 (P2): quoted suffix strip, anchored substitutions, nested
    # substring operand, and conservative unresolved-modifier fallback.
    for mod_label, mod_cmd, mod_env in (
        ("quoted-suffix", '${HOOK%".bak"}', lambda e: {"HOOK": f"{e}.bak"}),
        ("anchor-prefix", "${HOOK/#abc/}", lambda e: {"HOOK": f"abc{e}"}),
        ("anchor-suffix", "${HOOK/%tmp/sh}", lambda e: {"HOOK": e[:-2] + "tmp"}),
        ("nested-substr", "${HOOK:1:${LEN}}", lambda e: {"HOOK": f"_{e}.bak", "LEN": str(len(e))}),
        ("quoted-slash-sub", '${HOOK/"/old/"//hooks/}', lambda e: {"HOOK": e.replace("/hooks/", "/old/", 1)}),
        ("unsupported-arith", "${HOOK:0:1*200}", lambda e: {"HOOK": e}),
        ("unresolved-op", "${HOOK@Q}", lambda e: {"HOOK": e}),
    ):
        h_mod = tmp_path / f"r9-{mod_label}"
        h_mod.mkdir()
        monkeypatch.setenv("HOME", str(h_mod))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_mod).ok
        r_mod = h_mod / ".cursor"
        gp_mod = h_mod / ".grok" / "hooks" / "tortoise.json"
        end_mod = str(r_mod / "hooks" / "tortoise-session-end.sh")
        start_mod = str(r_mod / "hooks" / "tortoise-session-start.sh")
        raw_mod = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": end_mod}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_mod}]}],
                "Stop": [{"hooks": [{
                    "type": "command",
                    "command": mod_cmd,
                    "env": mod_env(end_mod),
                }]}],
            }
        })
        gp_mod.write_text(raw_mod, encoding="utf-8")
        mod_findings = hook_install.detect_install(r_mod, "cursor", home=h_mod)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in mod_findings
        ), (mod_label, mod_findings)
        assert hook_install.upgrade_install(r_mod, "cursor", home=h_mod).refused is not None, mod_label
        assert not install_capture("cursor", home=h_mod).ok, mod_label
        assert not remove_capture("cursor", home=h_mod).ok, mod_label
        assert (r_mod / "hooks" / "tortoise-session-end.sh").is_file()
        assert gp_mod.read_text(encoding="utf-8") == raw_mod

    # Finding #4 (P2): custom $GROK_HOME matching symlinked ~/.grok is still recorded.
    h_sl = tmp_path / "r9-symlink-default-grok"
    h_sl.mkdir()
    custom_sl = tmp_path / "r9-custom-sl"
    custom_sl.mkdir()
    (h_sl / ".grok").symlink_to(custom_sl)
    monkeypatch.setenv("HOME", str(h_sl))
    monkeypatch.setenv("GROK_HOME", str(custom_sl))
    assert install_capture("cursor", home=h_sl).ok
    ledger_sl = h_sl / ".tortoise" / "grok-companion-roots.json"
    assert ledger_sl.is_file()
    assert str(custom_sl) in json.loads(ledger_sl.read_text(encoding="utf-8"))["roots"]
    (h_sl / ".grok").unlink()
    monkeypatch.delenv("GROK_HOME", raising=False)
    rm_sl = remove_capture("cursor", home=h_sl, include_inject=True)
    assert rm_sl.ok, rm_sl.error
    assert not (custom_sl / "hooks" / "tortoise.json").exists()

    # Same scenario with ~/.grok -> custom_sl still present when $GROK_HOME is
    # unset: exercises ledger recording (Finding #4) together with symlink dedupe.
    h_sl2 = tmp_path / "r9-symlink-default-grok-live"
    h_sl2.mkdir()
    custom_sl2 = tmp_path / "r9-custom-sl-live"
    custom_sl2.mkdir()
    (h_sl2 / ".grok").symlink_to(custom_sl2)
    monkeypatch.setenv("HOME", str(h_sl2))
    monkeypatch.setenv("GROK_HOME", str(custom_sl2))
    assert install_capture("cursor", home=h_sl2).ok
    ledger_sl2 = h_sl2 / ".tortoise" / "grok-companion-roots.json"
    assert ledger_sl2.is_file()
    assert str(custom_sl2) in json.loads(ledger_sl2.read_text(encoding="utf-8"))["roots"]
    monkeypatch.delenv("GROK_HOME", raising=False)
    rm_sl2 = remove_capture("cursor", home=h_sl2, include_inject=True)
    assert rm_sl2.ok, rm_sl2.error
    assert not (custom_sl2 / "hooks" / "tortoise.json").exists()

    # Finding #5 (P2): explicit --dir with nonexistent HOME still routes to $GROK_HOME.
    nonexistent_home = tmp_path / "r9-nonexistent-home"
    custom_ne = tmp_path / "r9-custom-ne"
    monkeypatch.setenv("HOME", str(nonexistent_home))
    monkeypatch.setenv("GROK_HOME", str(custom_ne))
    resolved_ne = hook_install.explicit_dir_root(layout, Path.home() / ".cursor")
    up_ne = hook_install.upgrade_install(resolved_ne, "cursor")
    assert up_ne.ok, up_ne.refused
    assert up_ne.findings_after == [], up_ne.findings_after
    assert (custom_ne / "hooks" / "tortoise.json").is_file()
    assert not (nonexistent_home / ".grok").exists()


def test_grok_companion_refuses_path_overlap_dormant_foreign_and_quoted_glob(
    tmp_path, monkeypatch
):
    from tortoise.capture_install import remove_capture

    # 1. $GROK_HOME overlapping the primary settings file path: refused in the
    #    write-free preflight AND the real run, before any directory is created.
    h_ov = tmp_path / "overlap"
    h_ov.mkdir()
    monkeypatch.setenv("HOME", str(h_ov))
    monkeypatch.setenv("GROK_HOME", str(h_ov / ".cursor" / "hooks.json"))
    dry = install_capture("cursor", home=h_ov, dry_run=True)
    assert not dry.ok and "overlaps" in (dry.error or ""), dry
    real = install_capture("cursor", home=h_ov)
    assert not real.ok and "overlaps" in (real.error or ""), real
    assert not (h_ov / ".cursor").exists()
    ov_findings = hook_install.detect_install(h_ov / ".cursor", "cursor", home=h_ov)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking for f in ov_findings
    ), ov_findings
    assert hook_install.upgrade_install(
        h_ov / ".cursor", "cursor", home=h_ov
    ).refused is not None
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 2. Quoted-glob parameter-modifier forms treat quoted metacharacters as
    #    literals under /bin/sh, so they resolve to our script: ambiguous → refuse
    #    everywhere rather than delete the script under a surviving registration.
    #    (Shell-local variable tracking moved to #17416 per decision 1a2b02fd573.)
    for label, cmd, handler_env in (
        ("quoted-glob-modifier", '${HOOK%%"*"}', lambda end: {"HOOK": end + "*"}),
        ("quoted-glob-modifier-single", "${HOOK%%'*'}", lambda end: {"HOOK": end + "*"}),
        ("quoted-bracket-dq-hyphen", '${HOOK%["-"]}', lambda end: {"HOOK": end + "-"}),
        ("quoted-bracket-sq-hyphen", "${HOOK%['-']}", lambda end: {"HOOK": end + "-"}),
        ("quoted-bracket-bs-hyphen", r'${HOOK%[\-]}', lambda end: {"HOOK": end + "-"}),
        ("quoted-bracket-dq-rbracket", '${HOOK%["]"]}', lambda end: {"HOOK": end + "]"}),
        ("quoted-bracket-bs-rbracket", r'${HOOK%[\]]}', lambda end: {"HOOK": end + "]"}),
        ("quoted-bracket-dq-caret", '${HOOK%["^"]}', lambda end: {"HOOK": end + "^"}),
        ("quoted-bracket-dq-range-hyphen", '${HOOK%["a-z"]}', lambda end: {"HOOK": end + "-"}),
        ("quoted-sub-dq-star", '${HOOK/"*"/}', lambda end: {"HOOK": end + "*"}),
        ("quoted-sub-suffix-dq-hyphen", '${HOOK/%["-"]/}', lambda end: {"HOOK": end + "-"}),
        ("quoted-sub-prefix-dq-hyphen", '${HOOK/#["-"]/}', lambda end: {"HOOK": "-" + end}),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        start_script = str(root / "hooks" / "tortoise-session-start.sh")
        cursor_before = (root / "hooks.json").read_text(encoding="utf-8")
        handler = {
            "type": "command",
            "command": cmd.replace("{hooks}", str(root / "hooks")),
        }
        if handler_env is not None:
            handler["env"] = handler_env(end_script)
        raw_grok = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [handler]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_script}]}],
            }
        })
        gp.write_text(raw_grok, encoding="utf-8")
        findings = hook_install.detect_install(root, "cursor", home=home)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None, label
        assert not install_capture("cursor", home=home).ok, label
        assert not remove_capture("cursor", home=home).ok, label
        assert gp.read_text(encoding="utf-8") == raw_grok
        assert (root / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (root / "hooks" / "tortoise-session-end.sh").is_file()

    # 2b. Stop-event reproduction: standard SessionEnd/SessionStart plus a Stop
    #     handler whose quoted bracket resolves to our script must refuse removal.
    h_stop_qb = tmp_path / "quoted-bracket-stop-repro"
    h_stop_qb.mkdir()
    monkeypatch.setenv("HOME", str(h_stop_qb))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_stop_qb).ok
    r_stop_qb = h_stop_qb / ".cursor"
    gp_stop_qb = h_stop_qb / ".grok" / "hooks" / "tortoise.json"
    end_stop_qb = str(r_stop_qb / "hooks" / "tortoise-session-end.sh")
    doc_stop_qb = json.loads(gp_stop_qb.read_text(encoding="utf-8"))
    doc_stop_qb["hooks"]["Stop"] = [{
        "hooks": [{
            "type": "command",
            "command": '${HOOK%["-"]}',
            "env": {"HOOK": end_stop_qb + "-"},
        }]
    }]
    raw_stop_qb = json.dumps(doc_stop_qb)
    gp_stop_qb.write_text(raw_stop_qb, encoding="utf-8")
    stop_qb_findings = hook_install.detect_install(r_stop_qb, "cursor", home=h_stop_qb)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
        for f in stop_qb_findings
    ), stop_qb_findings
    assert hook_install.upgrade_install(r_stop_qb, "cursor", home=h_stop_qb).refused is not None
    assert not install_capture("cursor", home=h_stop_qb).ok
    assert not remove_capture("cursor", home=h_stop_qb).ok
    assert gp_stop_qb.read_text(encoding="utf-8") == raw_stop_qb
    assert (r_stop_qb / "hooks" / "tortoise-session-end.sh").is_file()

    # 2b-ii. Additional Stop-event regressions: unquoted variable patterns (glob,
    #        bracket, and component-aware fallback), nested braced defaults /
    #        alternates / command substitution, empty-value wildcard substitution,
    #        and empty anchored suffix insertion must refuse removal rather than dangle.
    for label, cmd, handler_env in (
        (
            "stop-unquoted-var-glob",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda _home, hooks, _end: {"HOOK": f"{hooks}/unused", "X": "/*"},
        ),
        (
            "stop-unquoted-var-bracket-hooks",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda _home, hooks, _end: {"HOOK": f"{hooks}/unused", "X": "/[a-z]*"},
        ),
        (
            "stop-unquoted-var-eq-hooks",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda _home, hooks, _end: {"HOOK": f"{hooks}/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "stop-unquoted-var-bracket-home",
            "${HOOK%$X}/.cursor/hooks/tortoise-session-end.sh",
            lambda home, _hooks, _end: {"HOOK": f"{home}/unused", "X": "/[a-z]*"},
        ),
        (
            "stop-unquoted-var-eq-home",
            "${HOOK%$X}/.cursor/hooks/tortoise-session-end.sh",
            lambda home, _hooks, _end: {"HOOK": f"{home}/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "stop-unset-plain-nested-home",
            "${HOOK%X${MISSING}}/.cursor/hooks/tortoise-session-end.sh",
            lambda home, _hooks, _end: {"HOOK": f"{home}X"},
        ),
        (
            "stop-unset-nested-colon-plus",
            "${HOOK%X${MISSING:+Y}}/.cursor/hooks/tortoise-session-end.sh",
            lambda home, _hooks, _end: {"HOOK": f"{home}X"},
        ),
        (
            "stop-unset-nested-plus",
            "${HOOK%X${MISSING+Y}}/.cursor/hooks/tortoise-session-end.sh",
            lambda home, _hooks, _end: {"HOOK": f"{home}X"},
        ),
        (
            "stop-dynamic-leaf-plain-default",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT%${MISSING:-X}}.sh",
            lambda _home, _hooks, _end: {"EVENT": "endX"},
        ),
        (
            "stop-dynamic-leaf-cmdsub-default",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT%${MISSING:-$(echo X)}}.sh",
            lambda _home, _hooks, _end: {"EVENT": "endX"},
        ),
        (
            "stop-dotdot-plain-default",
            "${HOOK%${MISSING:-/unused}}/../hooks/tortoise-session-end.sh",
            lambda _home, hooks, _end: {"HOOK": f"{hooks}/unused"},
        ),
        (
            "stop-dotdot-cmdsub-default",
            "${HOOK%${MISSING:-$(echo /unused)}}/../hooks/tortoise-session-end.sh",
            lambda _home, hooks, _end: {"HOOK": f"{hooks}/unused"},
        ),
        (
            "stop-strip-log-append-sh",
            "${LOG%$X}.sh",
            lambda _home, hooks, _end: {"LOG": f"{hooks}/tortoise-session-end.log", "X": ".[[=l=]]og"},
        ),
        (
            "stop-rewrite-log-to-sh",
            "${LOG/[[=l=]]og/sh}",
            lambda _home, hooks, _end: {"LOG": f"{hooks}/tortoise-session-end.log"},
        ),
        (
            "stop-delete-sub-leaf-xsh",
            "${LOG//[[=X=]]/}",
            lambda _home, hooks, _end: {"LOG": f"{hooks}/tortoise-session-end.Xsh"},
        ),
        (
            "stop-delete-sub-dir-hooksx",
            "${LOG//[[=X=]]/}",
            lambda _home, hooks, _end: {"LOG": f"{hooks}X/tortoise-session-end.sh"},
        ),
        (
            "stop-delete-sub-leaf-xend",
            "${LOG//[[=X=]]/}",
            lambda _home, hooks, _end: {"LOG": f"{hooks}/tortoise-session-Xend.sh"},
        ),
        (
            "stop-dynamic-leaf-prefix-strip-xend",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT#${MISSING:-$(echo X)}}.sh",
            lambda _home, _hooks, _end: {"EVENT": "Xend"},
        ),
        (
            "stop-dynamic-leaf-delete-sub-exnd",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT//[[=X=]]/}.sh",
            lambda _home, _hooks, _end: {"EVENT": "eXnd"},
        ),
        (
            "stop-nested-dquote-default",
            '${HOOK%${MISSING:-"X"}}',
            lambda _home, _hooks, end: {"HOOK": end + "X"},
        ),
        (
            "stop-nested-cmdsub-default",
            '${HOOK%${MISSING:-$(echo X)}}',
            lambda _home, _hooks, end: {"HOOK": end + "X"},
        ),
        (
            "stop-empty-val-wildcard-sub",
            "${HOOK/*/$X}",
            lambda _home, _hooks, end: {"HOOK": "", "X": end},
        ),
        (
            "stop-empty-anchored-suffix",
            "${HOOK/%/.sh}",
            lambda _home, _hooks, end: {"HOOK": end.removesuffix(".sh")},
        ),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok, label
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        hooks_dir = str(root / "hooks")
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        cursor_before = (root / "hooks.json").read_text(encoding="utf-8")
        doc = json.loads(gp.read_text(encoding="utf-8"))
        doc["hooks"]["Stop"] = [{
            "hooks": [{
                "type": "command",
                "command": cmd,
                "env": handler_env(str(home), hooks_dir, end_script),
            }]
        }]
        raw_doc = json.dumps(doc)
        gp.write_text(raw_doc, encoding="utf-8")
        findings = hook_install.detect_install(root, "cursor", home=home)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None, label
        assert not install_capture("cursor", home=home).ok, label
        assert not remove_capture("cursor", home=home).ok, label
        assert gp.read_text(encoding="utf-8") == raw_doc, label
        assert (root / "hooks.json").read_text(encoding="utf-8") == cursor_before, label
        assert (root / "hooks" / "tortoise-session-end.sh").is_file(), label

    # 2c. Foreign controls: quoted bracket expressions that do NOT match our
    #     script under /bin/sh (and unresolved POSIX bracket sub-expressions on
    #     unrelated env vars) stay foreign and are preserved on uninstall.
    for label, cmd, handler_env in (
        ("foreign-bracket-dq-hyphen-vs-x", '${HOOK%["-"]}', lambda end: {"HOOK": end + "x"}),
        ("foreign-bracket-dq-caret-vs-hyphen", '${HOOK%["^"]}', lambda end: {"HOOK": end + "-"}),
        ("foreign-bracket-dq-az-vs-b", '${HOOK%["a-z"]}', lambda end: {"HOOK": end + "b"}),
        ("foreign-posix-alpha-utf8", '${LOG%["x"][[:alpha:]]}', lambda _end: {"LOG": "/tmp/other.logxé"}),
        ("foreign-posix-neg-alpha-utf8", '${LOG%["x"][![:alpha:]]}', lambda _end: {"LOG": "/tmp/other.logxé"}),
        ("foreign-posix-eq", '${LOG%["X"[=Q=]]}', lambda _end: {"LOG": "/tmp/other.logX"}),
        ("foreign-posix-nosuch-suball", '${LOG//[[:nosuch:]]/}', lambda _end: {"LOG": "/tmp/other.logX"}),
        ("foreign-leading-caret", '${LOG%[^"X"]}', lambda _end: {"LOG": "/tmp/other.logX"}),
        ("foreign-quoted-env-sq-bracket", "${HOOK%['$X']}", lambda end: {"HOOK": end + "B", "X": "A-Z"}),
        ("foreign-quoted-env-dq-bracket", '${HOOK%["$X"]}', lambda end: {"HOOK": end + "B", "X": "A-Z"}),
        ("foreign-unquoted-env-bracket", "${LOG%[$X]}", lambda _end: {"LOG": "/tmp/other.logX", "X": "A-Z"}),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok, label
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        stop_entry = [{
            "hooks": [{
                "type": "command",
                "command": cmd,
                "env": handler_env(end_script),
            }]
        }]
        doc = json.loads(gp.read_text(encoding="utf-8"))
        doc["hooks"]["Stop"] = stop_entry
        gp.write_text(json.dumps(doc), encoding="utf-8")
        assert hook_install.detect_install(root, "cursor", home=home) == [], label
        rm_res = remove_capture("cursor", home=home)
        assert rm_res.ok, (label, rm_res)
        assert not (root / "hooks" / "tortoise-session-end.sh").exists(), label
        remaining = json.loads(gp.read_text(encoding="utf-8"))
        assert remaining["hooks"]["Stop"] == stop_entry, (label, remaining)

    for label, cmd, handler_env in (
        (
            "foreign-unquoted-var-glob-other-dir",
            "${OTHER%$X}/tortoise-session-end.sh",
            lambda _root, _hooks: {"OTHER": "/opt/other/hooks/unused", "X": "/*"},
        ),
        (
            "foreign-unquoted-var-bracket-other-dir",
            "${OTHER%$X}/tortoise-session-end.sh",
            lambda _root, _hooks: {"OTHER": "/opt/other/hooks/unused", "X": "/[a-z]*"},
        ),
        (
            "foreign-unquoted-var-bracket-other-script",
            "${HOOK%$X}/other-script.sh",
            lambda _root, hooks: {"HOOK": f"{hooks}/unused", "X": "/[a-z]*"},
        ),
        (
            "foreign-unquoted-var-bracket-plugins",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda root, _hooks: {"HOOK": f"{root}/plugins/unused", "X": "/[a-z]*"},
        ),
        (
            "foreign-unquoted-var-eq-plugins",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda root, _hooks: {"HOOK": f"{root}/plugins/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-unquoted-var-bracket-log",
            "${HOOK%$X}/tortoise-session-end.log",
            lambda _root, hooks: {"HOOK": f"{hooks}/unused", "X": "/[a-z]*"},
        ),
        (
            "foreign-unquoted-var-eq-log",
            "${HOOK%$X}/tortoise-session-end.log",
            lambda _root, hooks: {"HOOK": f"{hooks}/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-unquoted-var-eq-hooks-backup",
            "${HOOK%$X}/tortoise-session-end.sh",
            lambda _root, hooks: {"HOOK": f"{hooks}-backup/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-unquoted-var-eq-plugins-suffix",
            "${HOOK%$X}/plugins/tortoise-session-end.sh",
            lambda root, _hooks: {"HOOK": f"{root}/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-unquoted-var-eq-other-home",
            "${HOOK%$X}/.cursor/hooks/tortoise-session-end.sh",
            lambda _root, _hooks: {"HOOK": "/opt/other/unused", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-unset-nested-colon-plus-other-home",
            "${HOOK%X${MISSING:+Y}}/.cursor/hooks/tortoise-session-end.sh",
            lambda _root, _hooks: {"HOOK": "/opt/otherX"},
        ),
        (
            "foreign-echo-log-eq",
            "/bin/echo ${LOG%$X}",
            lambda _root, hooks: {"LOG": f"{hooks}/tortoise-session-end.log", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-echo-plugins-eq",
            "/bin/echo ${LOG%$X}",
            lambda root, _hooks: {"LOG": f"{root}/plugins/tortoise-session-end.sh", "X": "/[[=Q=]]*"},
        ),
        (
            "foreign-echo-log-delete-sub",
            "/bin/echo ${LOG//[[=Q=]]/}",
            lambda _root, hooks: {"LOG": f"{hooks}/tortoise-session-end.log"},
        ),
        (
            "foreign-echo-plugins-delete-sub",
            "/bin/echo ${LOG//[[=Q=]]/}",
            lambda root, _hooks: {"LOG": f"{root}/plugins/tortoise-session-end.sh"},
        ),
        (
            "foreign-dynamic-leaf-cmdsub-log",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT%${MISSING:-$(echo X)}}.log",
            lambda _root, _hooks: {"EVENT": "endX"},
        ),
        (
            "foreign-dynamic-leaf-suffix-strip-audit",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT%${MISSING:-$(echo X)}}.sh",
            lambda _root, _hooks: {"EVENT": "auditX"},
        ),
        (
            "foreign-dynamic-leaf-prefix-strip-audit",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT#${MISSING:-$(echo X)}}.sh",
            lambda _root, _hooks: {"EVENT": "Xaudit"},
        ),
        (
            "foreign-dynamic-leaf-delete-sub-audit",
            "$HOME/.cursor/hooks/tortoise-session-${EVENT//[[=X=]]/}.sh",
            lambda _root, _hooks: {"EVENT": "auditX"},
        ),
        (
            "foreign-dotdot-cmdsub-plugins",
            "${HOOK%${MISSING:-$(echo /unused)}}/../plugins/tortoise-session-end.sh",
            lambda _root, hooks: {"HOOK": f"{hooks}/unused"},
        ),
        (
            "foreign-dotdot-cmdsub-other-dir",
            "${HOOK%${MISSING:-$(echo /unused)}}/../hooks/tortoise-session-end.sh",
            lambda _root, _hooks: {"HOOK": "/opt/other/hooks/unused"},
        ),
        (
            "foreign-nested-dquote-default",
            '${LOG%${MISSING:-"X"}}',
            lambda _root, _hooks: {"LOG": "/tmp/other.logX"},
        ),
        (
            "foreign-nested-cmdsub-default",
            '${LOG%${MISSING:-$(echo X)}}',
            lambda _root, _hooks: {"LOG": "/tmp/other.logX"},
        ),
        (
            "foreign-empty-val-wildcard-sub",
            "${LOG/*/$X}",
            lambda _root, _hooks: {"LOG": "", "X": "/tmp/other.sh"},
        ),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok, label
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        stop_entry = [{
            "hooks": [{
                "type": "command",
                "command": cmd,
                "env": handler_env(str(root), str(root / "hooks")),
            }]
        }]
        doc = json.loads(gp.read_text(encoding="utf-8"))
        doc["hooks"]["Stop"] = stop_entry
        gp.write_text(json.dumps(doc), encoding="utf-8")
        assert hook_install.detect_install(root, "cursor", home=home) == [], label
        rm_res = remove_capture("cursor", home=home)
        assert rm_res.ok, (label, rm_res)
        assert not (root / "hooks" / "tortoise-session-end.sh").exists(), label
        remaining = json.loads(gp.read_text(encoding="utf-8"))
        assert remaining["hooks"]["Stop"] == stop_entry, (label, remaining)

    # 2d. Unmodelable and locale-dependent POSIX bracket sub-expressions must
    #     preserve uncertainty via raw_ref across all 8 modifier operators and
    #     refuse removal when the referenced env var carries our script stem.
    for label, cmd, handler_env in (
        ("unmodeled-eq-pct", '${HOOK%["X"[=Q=]]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-pct2", '${HOOK%%["X"[=Q=]]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-hash", '${HOOK#["X"[=Q=]]}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-eq-hash2", '${HOOK##["X"[=Q=]]}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-eq-sub", '${HOOK/["X"[=Q=]]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-suball", '${HOOK//["X"[=Q=]]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-subpre", '${HOOK/#["X"[=Q=]]/}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-eq-subsuf", '${HOOK/%["X"[=Q=]]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-quoted-inner", '${HOOK%["X"[="Q"=]]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-eq-quoted-close", '${HOOK%["X"[=Q"=]"]]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-utf8-alpha", '${HOOK%["x"][[:alpha:]]}', lambda end: {"HOOK": end + "xé"}),
        ("unmodeled-utf8-neg-alpha", '${HOOK%["x"][![:alpha:]]}', lambda end: {"HOOK": end + "xé"}),
        ("unmodeled-nosuch-suball", '${HOOK//[[:nosuch:]]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-dash", '${HOOK%[^"X"]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-pct2", '${HOOK%%[^"X"]}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-hash", '${HOOK#[^"X"]}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-leading-caret-hash2", '${HOOK##[^"X"]}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-leading-caret-sub", '${HOOK/[^"X"]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-suball", '${HOOK//[^"X"]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-subpre", '${HOOK/#[^"X"]/}', lambda end: {"HOOK": "X" + end}),
        ("unmodeled-leading-caret-subsuf", '${HOOK/%[^"X"]/}', lambda end: {"HOOK": end + "X"}),
        ("unmodeled-leading-caret-bash", '${HOOK%[^"X"]}', lambda end: {"HOOK": end + "Y"}),
        ("quoted-env-sq-bracket", "${HOOK%['$X']}", lambda end: {"HOOK": end + "X", "X": "A-Z"}),
        ("quoted-env-dq-bs-bracket", r'${HOOK%["\$X"]}', lambda end: {"HOOK": end + "X", "X": "A-Z"}),
        ("quoted-env-bs-bracket", r'${HOOK%[\$X]}', lambda end: {"HOOK": end + "X", "X": "A-Z"}),
        ("quoted-env-dq-range-bracket", '${HOOK%["$X"]}', lambda end: {"HOOK": end + "-", "X": "A-Z"}),
        ("quoted-env-dq-star", '${HOOK%%"$STAR"}', lambda end: {"HOOK": end + "*", "STAR": "*"}),
        ("quoted-env-sub-sq-bracket", "${HOOK/['$X']/}", lambda end: {"HOOK": end + "X", "X": "A-Z"}),
        ("unquoted-env-bracket-range", "${HOOK%[$X]}", lambda end: {"HOOK": end + "X", "X": "A-Z"}),
        ("cmd-subst-in-pattern", "${HOOK%$(echo X)}", lambda end: {"HOOK": end + "X"}),
    ):
        home = tmp_path / label
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=home).ok, label
        root = home / ".cursor"
        gp = home / ".grok" / "hooks" / "tortoise.json"
        end_script = str(root / "hooks" / "tortoise-session-end.sh")
        doc = json.loads(gp.read_text(encoding="utf-8"))
        doc["hooks"]["Stop"] = [{
            "hooks": [{
                "type": "command",
                "command": cmd,
                "env": handler_env(end_script),
            }]
        }]
        raw_doc = json.dumps(doc)
        gp.write_text(raw_doc, encoding="utf-8")
        findings = hook_install.detect_install(root, "cursor", home=home)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in findings
        ), (label, findings)
        assert hook_install.upgrade_install(root, "cursor", home=home).refused is not None, label
        assert not install_capture("cursor", home=home).ok, label
        assert not remove_capture("cursor", home=home).ok, label
        assert gp.read_text(encoding="utf-8") == raw_doc
        assert (root / "hooks" / "tortoise-session-end.sh").is_file()

    # 3. A wrong-case companion file holding a FOREIGN handler is never renamed
    #    into Grok Build's discoverable name (that would activate a dormant command).
    h_wc = tmp_path / "wrong-case-foreign"
    h_wc.mkdir()
    monkeypatch.setenv("HOME", str(h_wc))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_wc).ok
    r_wc = h_wc / ".cursor"
    gp_wc = h_wc / ".grok" / "hooks" / "tortoise.json"
    end_wc = str(r_wc / "hooks" / "tortoise-session-end.sh")
    start_wc = str(r_wc / "hooks" / "tortoise-session-start.sh")
    foreign_doc = json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": end_wc}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_wc}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "/bin/foreign-stop"}]}],
        }
    })
    gp_wc.write_text(foreign_doc, encoding="utf-8")
    with monkeypatch.context() as m_wc:
        m_wc.setattr(
            hook_install, "_companion_path_state", lambda root, comp: ("present", comp),
        )
        m_wc.setattr(
            hook_install,
            "_companion_dir_discoverability",
            lambda comp, *, file_present: ("wrong_case", "TORTOISE.JSON"),
        )
        wc_findings = hook_install.detect_install(r_wc, "cursor", home=h_wc)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and hook_install.is_manual_fix(f.kind)
            for f in wc_findings
        ), wc_findings
        assert hook_install.upgrade_install(r_wc, "cursor", home=h_wc).refused is not None
        assert not install_capture("cursor", home=h_wc).ok
        assert gp_wc.read_text(encoding="utf-8") == foreign_doc

    # 4. Removal also refuses an overlapping $GROK_HOME (dry-run and real)
    #    without touching scripts or either registration file.
    h_rm_ov = tmp_path / "remove-overlap"
    h_rm_ov.mkdir()
    monkeypatch.setenv("HOME", str(h_rm_ov))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_rm_ov).ok
    r_rm_ov = h_rm_ov / ".cursor"
    gp_rm_ov = h_rm_ov / ".grok" / "hooks" / "tortoise.json"
    cursor_rm_before = (r_rm_ov / "hooks.json").read_text(encoding="utf-8")
    grok_rm_before = gp_rm_ov.read_text(encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(r_rm_ov / "hooks.json"))
    for dry_flag in (True, False):
        rm_res = remove_capture("cursor", home=h_rm_ov, dry_run=dry_flag)
        assert not rm_res.ok and "overlaps" in (rm_res.error or ""), (dry_flag, rm_res)
    assert (r_rm_ov / "hooks.json").read_text(encoding="utf-8") == cursor_rm_before
    assert gp_rm_ov.read_text(encoding="utf-8") == grok_rm_before
    assert (r_rm_ov / "hooks" / "tortoise-session-end.sh").is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 5. Case-insensitive overlap ($GROK_HOME=$HOME/.cursor/HOOKS.JSON) refuses
    #    before any directory or file is created (on real CI FS and simulated).
    real_ci_probe = hook_install._is_case_insensitive_fs
    ci_modes = [True]
    if real_ci_probe(tmp_path):
        ci_modes.insert(0, False)
    for idx, force_ci in enumerate(ci_modes):
        h_ci = tmp_path / f"overlap-ci-{idx}"
        h_ci.mkdir()
        monkeypatch.setenv("HOME", str(h_ci))
        monkeypatch.setenv("GROK_HOME", str(h_ci / ".cursor" / "HOOKS.JSON"))
        if force_ci:
            monkeypatch.setattr(hook_install, "_is_case_insensitive_fs", lambda _p: True)
        else:
            monkeypatch.setattr(hook_install, "_is_case_insensitive_fs", real_ci_probe)
        for dry_flag in (True, False):
            ci_inst = install_capture("cursor", home=h_ci, dry_run=dry_flag)
            assert not ci_inst.ok and "overlaps" in (ci_inst.error or ""), (force_ci, dry_flag, ci_inst)
            ci_up = hook_install.upgrade_install(h_ci / ".cursor", "cursor", home=h_ci, dry_run=dry_flag)
            assert ci_up.refused is not None and "overlaps" in ci_up.refused, (force_ci, dry_flag, ci_up)
            ci_rm = remove_capture("cursor", home=h_ci, dry_run=dry_flag)
            assert not ci_rm.ok and "overlaps" in (ci_rm.error or ""), (force_ci, dry_flag, ci_rm)
        ci_findings = hook_install.detect_install(h_ci / ".cursor", "cursor", home=h_ci)
        assert any(f.blocking and "overlaps" in f.detail for f in ci_findings), (force_ci, ci_findings)
        assert not (h_ci / ".cursor").exists()
        assert not (h_ci / ".grok").exists()
    monkeypatch.setattr(hook_install, "_is_case_insensitive_fs", real_ci_probe)
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 6. Foreign commands mentioning a .log sibling beside resolved modifiers or
    #    unset variables remain foreign and are preserved through removal.
    monkeypatch.delenv("LEVEL", raising=False)
    monkeypatch.delenv("UNSET_VAR", raising=False)
    for label, cmd in (
        ("resolved-modifier-log", '/bin/echo "${LEVEL:-info}" tortoise-session-end.log'),
        ("unset-var-log", '/bin/echo "$UNSET_VAR" tortoise-session-end.log'),
        ("workspace-hook-unset-arg", '"$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh" "${LEVEL:-info}"'),
        ("foreign-log-sha256", 'LOG=/tmp/tortoise-session-end.log; echo "${LOG%.log}.sha256"'),
    ):
        h_ok = tmp_path / label
        h_ok.mkdir()
        monkeypatch.setenv("HOME", str(h_ok))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_ok).ok
        r_ok = h_ok / ".cursor"
        gp_ok = h_ok / ".grok" / "hooks" / "tortoise.json"
        doc_ok = json.loads(gp_ok.read_text(encoding="utf-8"))
        doc_ok["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": cmd}]}]
        gp_ok.write_text(json.dumps(doc_ok), encoding="utf-8")
        assert hook_install.detect_install(r_ok, "cursor", home=h_ok) == [], label
        assert install_capture("cursor", home=h_ok).ok, label
        assert hook_install.upgrade_install(r_ok, "cursor", home=h_ok).refused is None, label
        rm_ok = remove_capture("cursor", home=h_ok)
        assert rm_ok.ok, (label, rm_ok)
        kept = json.loads(gp_ok.read_text(encoding="utf-8"))
        assert kept["hooks"]["Stop"] == [{"hooks": [{"type": "command", "command": cmd}]}], label

    # 7. Equivalent filesystem paths (double leading slash and NFC/NFD forms)
    #    refuse overlap cleanly across detect, install, upgrade, and remove.
    for label, make_home, make_grok in (
        (
            "double-slash",
            lambda base: base / "double-slash",
            lambda h: "/" + str(h / ".cursor" / "hooks.json"),
        ),
        (
            "nfc-nfd",
            lambda base: base / "caf\u00e9",
            lambda h: str((h.parent / "cafe\u0301") / ".cursor" / "hooks.json"),
        ),
    ):
        h_eq = make_home(tmp_path)
        h_eq.mkdir()
        r_eq = h_eq / ".cursor"
        monkeypatch.setenv("HOME", str(h_eq))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_eq).ok, label
        monkeypatch.setenv("GROK_HOME", make_grok(h_eq))
        with monkeypatch.context() as m_eq:
            if label == "nfc-nfd" and not real_ci_probe(tmp_path):
                m_eq.setattr(hook_install, "_is_case_insensitive_fs", lambda _p: True)
            eq_findings = hook_install.detect_install(r_eq, "cursor", home=h_eq)
            assert any(f.blocking and "overlaps" in f.detail for f in eq_findings), (
                label, eq_findings,
            )
            for dry_flag in (True, False):
                eq_inst = install_capture("cursor", home=h_eq, dry_run=dry_flag)
                assert not eq_inst.ok and "overlaps" in (eq_inst.error or ""), (
                    label, dry_flag, eq_inst,
                )
                eq_up = hook_install.upgrade_install(r_eq, "cursor", home=h_eq, dry_run=dry_flag)
                assert eq_up.refused is not None and "overlaps" in eq_up.refused, (
                    label, dry_flag, eq_up,
                )
                eq_rm = remove_capture("cursor", home=h_eq, dry_run=dry_flag)
                assert not eq_rm.ok and "overlaps" in (eq_rm.error or ""), (
                    label, dry_flag, eq_rm,
                )
        assert (r_eq / "hooks.json").is_file(), label
        assert (r_eq / "hooks" / "tortoise-session-end.sh").is_file(), label
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 8. Wrong-case TORTOISE.JSON under a '$'-containing HOME refuses cleanly
    #    with blocking settings-unreadable-entry instead of raising ValueError.
    h_cash = tmp_path / "cash$root"
    h_cash.mkdir()
    monkeypatch.setenv("HOME", str(h_cash))
    monkeypatch.delenv("GROK_HOME", raising=False)
    p_cash = h_cash / ".grok" / "hooks" / "TORTOISE.JSON"
    p_cash.parent.mkdir(parents=True)
    p_cash.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/bin/echo ok"}]}]}}),
        encoding="utf-8",
    )
    cash_findings = hook_install.detect_install(h_cash / ".cursor", "cursor", home=h_cash)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking and f.source == "companion"
        for f in cash_findings
    ), cash_findings
    cash_up = hook_install.upgrade_install(h_cash / ".cursor", "cursor", home=h_cash)
    assert cash_up.refused is not None, cash_up

    # 9. Non-ASCII homes containing Unicode special-casing letters (Işık, Straße)
    #    must still detect case-insensitive overlap without partial writes.
    if real_ci_probe(tmp_path):
        for non_ascii_name in ("Işık", "Straße"):
            h_na = tmp_path / non_ascii_name
            h_na.mkdir()
            assert hook_install._is_case_insensitive_fs(h_na) is True, non_ascii_name
        h_tr = tmp_path / "Işık"
        r_tr = h_tr / ".cursor"
        with monkeypatch.context() as m_tr:
            m_tr.setenv("HOME", str(h_tr))
            m_tr.setenv("GROK_HOME", str(r_tr / "HOOKS.JSON"))
            tr_findings = hook_install.detect_install(r_tr, "cursor", home=h_tr)
            assert any(f.blocking and "overlaps" in f.detail for f in tr_findings), tr_findings
            for dry_flag in (True, False):
                tr_inst = install_capture("cursor", home=h_tr, dry_run=dry_flag)
                assert not tr_inst.ok and "overlaps" in (tr_inst.error or ""), (dry_flag, tr_inst)
                tr_up = hook_install.upgrade_install(r_tr, "cursor", home=h_tr, dry_run=dry_flag)
                assert tr_up.refused is not None and "overlaps" in tr_up.refused, (dry_flag, tr_up)
                tr_rm = remove_capture("cursor", home=h_tr, dry_run=dry_flag)
                assert not tr_rm.ok and "overlaps" in (tr_rm.error or ""), (dry_flag, tr_rm)
            assert not (h_tr / ".cursor").exists()
            assert not (h_tr / ".grok").exists()

    # 10. Stem-only case variant TORTOISE.json (already discoverable lowercase .json)
    #     with a foreign Stop handler stays repairable and preserves the handler,
    #     while dormant TORTOISE.JSON with the same handler still refuses everywhere.
    stop_handler = [{"hooks": [{"type": "command", "command": "/bin/echo ok"}]}]
    stem_doc = json.dumps({"hooks": {"Stop": stop_handler}})
    stem_modes = ["mock"]
    if real_ci_probe(tmp_path):
        stem_modes.insert(0, "real")
    for stem_mode in stem_modes:
        for op in ("install", "upgrade"):
            h_stem = tmp_path / f"stem-case-{stem_mode}-{op}"
            h_stem.mkdir()
            r_stem = h_stem / ".cursor"
            gp_dir = h_stem / ".grok" / "hooks"
            gp_dir.mkdir(parents=True)
            disk_name = "TORTOISE.json" if stem_mode == "real" else "tortoise.json"
            (gp_dir / disk_name).write_text(stem_doc, encoding="utf-8")
            with monkeypatch.context() as m_stem:
                m_stem.setenv("HOME", str(h_stem))
                m_stem.delenv("GROK_HOME", raising=False)
                rename_calls: list[tuple[Path, Path]] = []
                if stem_mode == "mock":
                    m_stem.setattr(
                        hook_install,
                        "_companion_dir_discoverability",
                        lambda comp, *, file_present: ("wrong_case", "TORTOISE.json"),
                    )
                    real_rename = os.rename

                    def _fake_rename(src, dst, _real=real_rename, _calls=rename_calls, _dir=gp_dir):
                        _calls.append((Path(src), Path(dst)))
                        if Path(src) == _dir / "TORTOISE.json" and Path(dst) == _dir / "tortoise.json":
                            return None
                        return _real(src, dst)

                    m_stem.setattr(os, "rename", _fake_rename)
                stem_findings = hook_install.detect_install(r_stem, "cursor", home=h_stem)
                assert any(f.kind == "settings-case-mismatch" for f in stem_findings), (
                    stem_mode, op, stem_findings,
                )
                assert not any(f.kind == "settings-unreadable-entry" for f in stem_findings), (
                    stem_mode, op, stem_findings,
                )
                for dry_flag in (True, False):
                    if op == "install":
                        res = install_capture("cursor", home=h_stem, dry_run=dry_flag)
                        assert res.ok, (stem_mode, op, dry_flag, res)
                    else:
                        res = hook_install.upgrade_install(
                            r_stem, "cursor", home=h_stem, dry_run=dry_flag
                        )
                        assert res.refused is None and res.ok, (stem_mode, op, dry_flag, res)
                    if stem_mode == "mock":
                        expected_renames = (
                            [] if dry_flag else [(gp_dir / "TORTOISE.json", gp_dir / "tortoise.json")]
                        )
                        assert rename_calls == expected_renames, (
                            stem_mode, op, dry_flag, rename_calls,
                        )
                assert "tortoise.json" in os.listdir(gp_dir), (stem_mode, op, os.listdir(gp_dir))
                saved_doc = json.loads((gp_dir / "tortoise.json").read_text(encoding="utf-8"))
                assert saved_doc["hooks"]["Stop"] == stop_handler, (stem_mode, op, saved_doc)
    # Dormant TORTOISE.JSON with the exact same foreign Stop handler still refuses.
    h_dorm = tmp_path / "stem-dormant-upper"
    h_dorm.mkdir()
    r_dorm = h_dorm / ".cursor"
    gp_dorm_dir = h_dorm / ".grok" / "hooks"
    gp_dorm_dir.mkdir(parents=True)
    dorm_name = "TORTOISE.JSON" if real_ci_probe(tmp_path) else "tortoise.json"
    (gp_dorm_dir / dorm_name).write_text(stem_doc, encoding="utf-8")
    with monkeypatch.context() as m_dorm:
        m_dorm.setenv("HOME", str(h_dorm))
        m_dorm.delenv("GROK_HOME", raising=False)
        if not real_ci_probe(tmp_path):
            m_dorm.setattr(
                hook_install,
                "_companion_dir_discoverability",
                lambda comp, *, file_present: ("wrong_case", "TORTOISE.JSON"),
            )
        dorm_findings = hook_install.detect_install(r_dorm, "cursor", home=h_dorm)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking and f.source == "companion"
            for f in dorm_findings
        ), dorm_findings
        for dry_flag in (True, False):
            d_inst = install_capture("cursor", home=h_dorm, dry_run=dry_flag)
            assert not d_inst.ok, (dry_flag, d_inst)
            d_up = hook_install.upgrade_install(r_dorm, "cursor", home=h_dorm, dry_run=dry_flag)
            assert d_up.refused is not None, (dry_flag, d_up)

    # 11. Real APFS firmlink alias (/System/Volumes/Data${HOME}) refuses
    #     overlap pre-install and post-install without partial writes while
    #     leaving non-overlapping firmlinked $GROK_HOME usable.
    h_fm = tmp_path / "firmlink-overlap"
    h_fm.mkdir()
    h_fm_res = h_fm.resolve()
    data_fm = Path("/System/Volumes/Data" + str(h_fm_res))
    if data_fm.exists() and h_fm_res.samefile(data_fm):
        r_fm = h_fm / ".cursor"
        fm_groks = [str(data_fm / ".cursor" / "hooks.json")]
        if real_ci_probe(tmp_path):
            fm_groks.append(str(data_fm / ".CURSOR" / "HOOKS.JSON"))
        for fm_grok in fm_groks:
            with monkeypatch.context() as m_fm:
                m_fm.setenv("HOME", str(h_fm))
                m_fm.setenv("GROK_HOME", fm_grok)
                fm_findings = hook_install.detect_install(r_fm, "cursor", home=h_fm)
                assert any(f.blocking and "overlaps" in f.detail for f in fm_findings), (
                    fm_grok, fm_findings,
                )
                for dry_flag in (True, False):
                    fm_inst = install_capture("cursor", home=h_fm, dry_run=dry_flag)
                    assert not fm_inst.ok and "overlaps" in (fm_inst.error or ""), (
                        fm_grok, dry_flag, fm_inst,
                    )
                    fm_up = hook_install.upgrade_install(r_fm, "cursor", home=h_fm, dry_run=dry_flag)
                    assert fm_up.refused is not None and "overlaps" in fm_up.refused, (
                        fm_grok, dry_flag, fm_up,
                    )
                    fm_rm = remove_capture("cursor", home=h_fm, dry_run=dry_flag)
                    assert not fm_rm.ok and "overlaps" in (fm_rm.error or ""), (
                        fm_grok, dry_flag, fm_rm,
                    )
                assert not (h_fm / ".cursor").exists(), fm_grok
                assert not (h_fm / ".grok").exists(), fm_grok
        # Post-install overlap through the firmlink alias refuses without touching files.
        with monkeypatch.context() as m_fm_post:
            m_fm_post.setenv("HOME", str(h_fm))
            m_fm_post.delenv("GROK_HOME", raising=False)
            assert install_capture("cursor", home=h_fm).ok
            hooks_before = (r_fm / "hooks.json").read_text(encoding="utf-8")
            gp_fm = h_fm / ".grok" / "hooks" / "tortoise.json"
            grok_before = gp_fm.read_text(encoding="utf-8")
            m_fm_post.setenv("GROK_HOME", str(data_fm / ".cursor" / "hooks.json"))
            fm_post_findings = hook_install.detect_install(r_fm, "cursor", home=h_fm)
            assert any(f.blocking and "overlaps" in f.detail for f in fm_post_findings), (
                fm_post_findings,
            )
            for dry_flag in (True, False):
                assert not install_capture("cursor", home=h_fm, dry_run=dry_flag).ok, dry_flag
                assert hook_install.upgrade_install(
                    r_fm, "cursor", home=h_fm, dry_run=dry_flag
                ).refused is not None, dry_flag
                assert not remove_capture("cursor", home=h_fm, dry_run=dry_flag).ok, dry_flag
            assert (r_fm / "hooks.json").is_file()
            assert (r_fm / "hooks.json").read_text(encoding="utf-8") == hooks_before
            assert gp_fm.read_text(encoding="utf-8") == grok_before
            assert (r_fm / "hooks" / "tortoise-session-end.sh").is_file()
        # Non-overlapping firmlink control stays usable.
        h_fm_ok = tmp_path / "firmlink-control"
        h_fm_ok.mkdir()
        data_fm_ok = Path("/System/Volumes/Data" + str(h_fm_ok.resolve()))
        with monkeypatch.context() as m_fm_ok:
            m_fm_ok.setenv("HOME", str(h_fm_ok))
            m_fm_ok.setenv("GROK_HOME", str(data_fm_ok / ".grok"))
            assert install_capture("cursor", home=h_fm_ok).ok
            assert hook_install.detect_install(h_fm_ok / ".cursor", "cursor", home=h_fm_ok) == []
            assert remove_capture("cursor", home=h_fm_ok).ok

    # 12. Portable (st_dev, st_ino) ancestor-alias and hardlink overlap checks.
    h_alias = tmp_path / "alias-inode"
    h_alias.mkdir()
    r_alias = h_alias / ".cursor"
    alias_root = tmp_path / "mount-alias-root"
    real_stat = os.stat
    h_alias_stat = real_stat(h_alias)

    def _alias_stat(path, *args, **kwargs):
        if Path(os.fspath(path)) == alias_root:
            return h_alias_stat
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as m_alias:
        m_alias.setenv("HOME", str(h_alias))
        m_alias.setenv("GROK_HOME", str(alias_root / ".cursor" / "hooks.json"))
        m_alias.setattr(os, "stat", _alias_stat)
        alias_findings = hook_install.detect_install(r_alias, "cursor", home=h_alias)
        assert any(f.blocking and "overlaps" in f.detail for f in alias_findings), alias_findings
        for dry_flag in (True, False):
            a_inst = install_capture("cursor", home=h_alias, dry_run=dry_flag)
            assert not a_inst.ok and "overlaps" in (a_inst.error or ""), (dry_flag, a_inst)
            a_up = hook_install.upgrade_install(r_alias, "cursor", home=h_alias, dry_run=dry_flag)
            assert a_up.refused is not None and "overlaps" in a_up.refused, (dry_flag, a_up)
            a_rm = remove_capture("cursor", home=h_alias, dry_run=dry_flag)
            assert not a_rm.ok and "overlaps" in (a_rm.error or ""), (dry_flag, a_rm)
        assert not (h_alias / ".cursor").exists()
        assert not (h_alias / ".grok").exists()

    h_hl = tmp_path / "hardlink-overlap"
    h_hl.mkdir()
    r_hl = h_hl / ".cursor"
    alt_hl = tmp_path / "hardlink-grok"
    (alt_hl / "hooks").mkdir(parents=True)
    with monkeypatch.context() as m_hl:
        m_hl.setenv("HOME", str(h_hl))
        m_hl.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_hl).ok
        os.link(r_hl / "hooks.json", alt_hl / "hooks" / "tortoise.json")
        m_hl.setenv("GROK_HOME", str(alt_hl))
        hl_findings = hook_install.detect_install(r_hl, "cursor", home=h_hl)
        assert any(f.blocking and "overlaps" in f.detail for f in hl_findings), hl_findings
        for dry_flag in (True, False):
            hl_inst = install_capture("cursor", home=h_hl, dry_run=dry_flag)
            assert not hl_inst.ok and "overlaps" in (hl_inst.error or ""), (dry_flag, hl_inst)
            hl_up = hook_install.upgrade_install(r_hl, "cursor", home=h_hl, dry_run=dry_flag)
            assert hl_up.refused is not None and "overlaps" in hl_up.refused, (dry_flag, hl_up)
            hl_rm = remove_capture("cursor", home=h_hl, dry_run=dry_flag)
            assert not hl_rm.ok and "overlaps" in (hl_rm.error or ""), (dry_flag, hl_rm)

    # 13. Symlink + '..' traversal (HOME=<temp>/link/..) resolves symlinks
    #     before collapsing '..' across pre-install, post-install, and control.
    sym_parent = tmp_path / "sym-parent"
    actual_dir = sym_parent / "actual"
    actual_child = actual_dir / "child"
    actual_child.mkdir(parents=True)
    link_dir = sym_parent / "link"
    link_dir.symlink_to(actual_child)
    h_link = link_dir / ".."
    r_link = h_link / ".cursor"
    with monkeypatch.context() as m_lnk:
        m_lnk.setenv("HOME", str(h_link))
        m_lnk.setenv("GROK_HOME", str(actual_dir / ".cursor" / "hooks.json"))
        lnk_findings = hook_install.detect_install(r_link, "cursor", home=h_link)
        assert any(f.blocking and "overlaps" in f.detail for f in lnk_findings), lnk_findings
        for dry_flag in (True, False):
            l_inst = install_capture("cursor", home=h_link, dry_run=dry_flag)
            assert not l_inst.ok and "overlaps" in (l_inst.error or ""), (dry_flag, l_inst)
            l_up = hook_install.upgrade_install(r_link, "cursor", home=h_link, dry_run=dry_flag)
            assert l_up.refused is not None and "overlaps" in l_up.refused, (dry_flag, l_up)
            l_rm = remove_capture("cursor", home=h_link, dry_run=dry_flag)
            assert not l_rm.ok and "overlaps" in (l_rm.error or ""), (dry_flag, l_rm)
        assert not (actual_dir / ".cursor").exists()
        assert not (actual_dir / ".grok").exists()
    with monkeypatch.context() as m_lnk_post:
        m_lnk_post.setenv("HOME", str(actual_dir))
        m_lnk_post.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=actual_dir).ok
        hooks_lnk_before = (actual_dir / ".cursor" / "hooks.json").read_text(encoding="utf-8")
        m_lnk_post.setenv("HOME", str(h_link))
        m_lnk_post.setenv("GROK_HOME", str(actual_dir / ".cursor" / "hooks.json"))
        lnk_post_findings = hook_install.detect_install(r_link, "cursor", home=h_link)
        assert any(f.blocking and "overlaps" in f.detail for f in lnk_post_findings), (
            lnk_post_findings,
        )
        for dry_flag in (True, False):
            assert not install_capture("cursor", home=h_link, dry_run=dry_flag).ok, dry_flag
            assert hook_install.upgrade_install(
                r_link, "cursor", home=h_link, dry_run=dry_flag
            ).refused is not None, dry_flag
            assert not remove_capture("cursor", home=h_link, dry_run=dry_flag).ok, dry_flag
        assert (actual_dir / ".cursor" / "hooks.json").read_text(encoding="utf-8") == hooks_lnk_before
        assert (actual_dir / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
    sym_ctrl = tmp_path / "sym-parent-ctrl"
    actual_ctrl = sym_ctrl / "actual"
    actual_ctrl_child = actual_ctrl / "child"
    actual_ctrl_child.mkdir(parents=True)
    link_ctrl = sym_ctrl / "link"
    link_ctrl.symlink_to(actual_ctrl_child)
    h_link_ctrl = link_ctrl / ".."
    with monkeypatch.context() as m_lnk_ok:
        m_lnk_ok.setenv("HOME", str(h_link_ctrl))
        m_lnk_ok.setenv("GROK_HOME", str(actual_ctrl / ".grok"))
        assert (
            hook_install._companion_overlap_refusal(
                hook_install.get_layout("cursor"),
                h_link_ctrl / ".cursor",
                actual_ctrl / ".grok",
            )
            == ""
        )
        assert not any(
            "overlaps" in f.detail
            for f in hook_install.detect_install(h_link_ctrl / ".cursor", "cursor", home=h_link_ctrl)
        )
        assert install_capture("cursor", home=h_link_ctrl, dry_run=True).ok

    # 14. Companion ledger file path (.tortoise/grok-companion-roots.json)
    #     overlaps must refuse pre-install and post-install without creating
    #     directories, while pointing $GROK_HOME at .tortoise stays allowed.
    h_led = tmp_path / "ledger-overlap"
    h_led.mkdir()
    r_led = h_led / ".cursor"
    with monkeypatch.context() as m_led:
        m_led.setenv("HOME", str(h_led))
        m_led.setenv("GROK_HOME", str(h_led / hook_install.COMPANION_ROOTS_RELPATH))
        led_findings = hook_install.detect_install(r_led, "cursor", home=h_led)
        assert any(f.blocking and "overlaps" in f.detail for f in led_findings), led_findings
        for dry_flag in (True, False):
            led_inst = install_capture("cursor", home=h_led, dry_run=dry_flag)
            assert not led_inst.ok and "overlaps" in (led_inst.error or ""), (dry_flag, led_inst)
            led_up = hook_install.upgrade_install(r_led, "cursor", home=h_led, dry_run=dry_flag)
            assert led_up.refused is not None and "overlaps" in led_up.refused, (dry_flag, led_up)
            led_rm = remove_capture("cursor", home=h_led, dry_run=dry_flag)
            assert not led_rm.ok and "overlaps" in (led_rm.error or ""), (dry_flag, led_rm)
        assert not (h_led / ".cursor").exists()
        assert not (h_led / ".tortoise").exists()
    h_led_post = tmp_path / "ledger-overlap-post"
    h_led_post.mkdir()
    r_led_post = h_led_post / ".cursor"
    ledger_post = h_led_post / hook_install.COMPANION_ROOTS_RELPATH
    with monkeypatch.context() as m_led_post:
        m_led_post.setenv("HOME", str(h_led_post))
        m_led_post.setenv("GROK_HOME", str(h_led_post / "custom-grok"))
        assert install_capture("cursor", home=h_led_post).ok
        assert ledger_post.is_file()
        ledger_before = ledger_post.read_text(encoding="utf-8")
        m_led_post.setenv("GROK_HOME", str(ledger_post))
        led_post_findings = hook_install.detect_install(r_led_post, "cursor", home=h_led_post)
        assert any(f.blocking and "overlaps" in f.detail for f in led_post_findings), (
            led_post_findings,
        )
        for dry_flag in (True, False):
            assert not install_capture("cursor", home=h_led_post, dry_run=dry_flag).ok, dry_flag
            assert hook_install.upgrade_install(
                r_led_post, "cursor", home=h_led_post, dry_run=dry_flag
            ).refused is not None, dry_flag
            assert not remove_capture("cursor", home=h_led_post, dry_run=dry_flag).ok, dry_flag
        assert ledger_post.is_file()
        assert ledger_post.read_text(encoding="utf-8") == ledger_before
    h_led_ok = tmp_path / "ledger-control"
    h_led_ok.mkdir()
    with monkeypatch.context() as m_led_ok:
        m_led_ok.setenv("HOME", str(h_led_ok))
        m_led_ok.setenv("GROK_HOME", str(h_led_ok / ".tortoise"))
        assert install_capture("cursor", home=h_led_ok).ok
        assert hook_install.detect_install(h_led_ok / ".cursor", "cursor", home=h_led_ok) == []
        assert remove_capture("cursor", home=h_led_ok).ok

    # 15. Root aliases (symlinked ~/.cursor -> actual, and .CURSOR on CI FS)
    #     must catch ledger overlap even when callers omit home=.
    h_led_sym = tmp_path / "ledger-symlink-root"
    h_led_sym.mkdir()
    actual_led_root = h_led_sym / "actual"
    actual_led_root.mkdir()
    (h_led_sym / ".cursor").symlink_to(actual_led_root)
    with monkeypatch.context() as m_led_sym:
        m_led_sym.setenv("HOME", str(h_led_sym))
        m_led_sym.setenv("GROK_HOME", str(h_led_sym / hook_install.COMPANION_ROOTS_RELPATH))
        sym_led_findings = hook_install.detect_install(actual_led_root, "cursor")
        assert any(f.blocking and "overlaps" in f.detail for f in sym_led_findings), (
            sym_led_findings,
        )
        for dry_flag in (True, False):
            sym_led_up = hook_install.upgrade_install(actual_led_root, "cursor", dry_run=dry_flag)
            assert sym_led_up.refused is not None and "overlaps" in sym_led_up.refused, (
                dry_flag, sym_led_up,
            )
        assert not (h_led_sym / hook_install.COMPANION_ROOTS_RELPATH).exists()
    h_led_ci = tmp_path / "ledger-case-root"
    h_led_ci.mkdir()
    if hook_install._is_case_insensitive_fs(h_led_ci):
        ci_root = h_led_ci / ".CURSOR"
        with monkeypatch.context() as m_led_ci:
            m_led_ci.setenv("HOME", str(h_led_ci))
            m_led_ci.setenv("GROK_HOME", str(h_led_ci / hook_install.COMPANION_ROOTS_RELPATH))
            ci_led_findings = hook_install.detect_install(ci_root, "cursor")
            assert any(f.blocking and "overlaps" in f.detail for f in ci_led_findings), (
                ci_led_findings,
            )
            for dry_flag in (True, False):
                ci_led_up = hook_install.upgrade_install(ci_root, "cursor", dry_run=dry_flag)
                assert ci_led_up.refused is not None and "overlaps" in ci_led_up.refused, (
                    dry_flag, ci_led_up,
                )
            assert not (h_led_ci / ".tortoise").exists()


def test_shell_modifier_pattern_regex_quoted_brackets():
    """Quote-aware glob compilation matches POSIX shell rules without backtracking."""
    match_cases = [
        # Quoted literal -, ], ^, !, \ inside [...]
        ('["-"]', ["-"], ['"', "a"]),
        ("['-']", ["-"], ["'", "a"]),
        (r"[\-]", ["-"], ["\\", "a"]),
        ('["]"]', ["]"], ['"', "a"]),
        (r"[\]]", ["]"], ["\\", "a"]),
        ('["]"a]', ["]", "a"], ['"', "b"]),
        ('["^"]', ["^"], ["-", "a"]),
        ('["!"]', ["!"], ["-", "a"]),
        (r'["\\"]', ["\\"], ['"', "a"]),
        (r"[\\]", ["\\"], ["a"]),
        # Quoted hyphen disables range; unquoted hyphen with quoted endpoints forms range
        ('[a"-"z]', ["a", "-", "z"], ["b", "m"]),
        ('["a-z"]', ["a", "-", "z"], ["b", "m"]),
        (r"[a\-z]", ["a", "-", "z"], ["b", "m"]),
        ('["a"-z]', ["a", "b", "m", "z"], ["-", '"']),
        ('["-"-z]', ["-", ".", "a", "z"], [","]),
        ("[--z]", ["-", ".", "a", "z"], [","]),
        # Leading unquoted ], empty quotes, unclosed brackets, reversed ranges
        ("[]a]", ["]", "a"], ["b"]),
        ("[!]]", ["a", "-"], ["]"]),
        ('[""a]', ["a"], ['"', "b"]),
        ('[""]', ["[]"], ["a", "[", "]"]),
        ('[""]]', ["]"], ["a"]),
        ('[""!a]', ["!", "b"], ["a"]),
        (r"[\]", ["[]"], ["[", "]"]),
        ("[]", ["[]"], ["[", "]"]),
        ('["a"b', ["[ab"], ["[a", "[b"]),
        ("[z-a]", [], ["a", "b", "z", "-"]),
        ("[0z-a]", ["0"], ["a", "b", "z", "-"]),
        ("[!z-a]", ["a", "b", "z", "-"], []),
        # Non-leading caret stays literal
        ("[a^]", ["a", "^"], ["b"]),
        ("[!^a]", ["b", "-"], ["^", "a"]),
        # Quoted POSIX class syntax stays literal characters
        ('["[:alpha:]"]', ["[", ":", "a", "l", "p", "h", "]"], ["b", "Z"]),
        # Special regex characters stay literal without warnings
        ("[--]", ["-"], ["a"]),
        ("[&&]", ["&"], ["a"]),
        ("[~~]", ["~"], ["a"]),
        ("[||]", ["|"], ["a"]),
        ("[[[]", ["["], ["a"]),
    ]
    invalid_cases = [
        "[[:alpha:]]",
        "[![:alpha:]]",
        "[[:digit:]]",
        "[[:nosuch:]]",
        "[[=a=]]",
        '["X"[=Q=]]',
        '["X"[="Q"=]]',
        '["X"[=Q"=]"]]',
        '["X"[=Q\\=]]',
        '["X"[:al"ph"a:]]',
        "[[.ch.]]",
        "[a-[:digit:]]",
        "[[:digit:]-z]",
        "[^a]",
        '[^"X"]',
        "[^]]",
        '[""^a]',
        '["unclosed',
    ]

    with warnings.catch_warnings(record=True):
        warnings.simplefilter("error")
        for pat, should_match, should_not_match in match_cases:
            compiled, has_glob = hook_install._compile_shell_modifier_pattern(pat)
            assert compiled is not None, pat
            if pat not in (r"[\]", "[]", '[""]', '["a"b'):
                assert has_glob is True, pat
            else:
                assert has_glob is False, pat
            for sample in should_match:
                assert compiled.fullmatch(sample) is True, (pat, sample, compiled.tokens)
            for sample in should_not_match:
                assert compiled.fullmatch(sample) is False, (pat, sample, compiled.tokens)
        for pat in invalid_cases:
            compiled, has_glob = hook_install._compile_shell_modifier_pattern(pat)
            assert compiled is None and has_glob is True, (pat, compiled, has_glob)
        assert hook_install._compile_shell_modifier_pattern('"unclosed') == (None, False)
        assert (
            hook_install._expand_grok_shell_env('${HOOK//[[:nosuch:]]/}', {"HOOK": "/tmp/hook"})
            == '${HOOK//[[:nosuch:]]/}'
        )
        assert (
            hook_install._expand_grok_shell_env('${HOOK%["X"[=Q=]]}', {"HOOK": "/tmp/hookX"})
            == '${HOOK%["X"[=Q=]]}'
        )
        assert (
            hook_install._expand_grok_shell_env('${HOOK%["x"][[:alpha:]]}', {"HOOK": "/tmp/hookxé"})
            == '${HOOK%["x"][[:alpha:]]}'
        )
        assert (
            hook_install._expand_grok_shell_env('${HOOK%["x"][![:alpha:]]}', {"HOOK": "/tmp/hookxé"})
            == '${HOOK%["x"][![:alpha:]]}'
        )
        assert (
            hook_install._expand_grok_shell_env('${HOOK%[^"X"]}', {"HOOK": "/tmp/hookX"})
            == '${HOOK%[^"X"]}'
        )
        assert (
            hook_install._expand_grok_shell_env('${HOOK/[^"X"]/}', {"HOOK": "/tmp/hookX"})
            == '${HOOK/[^"X"]/}'
        )
        # Single-quoted replacement and pattern $VAR references never expand.
        assert (
            hook_install._expand_grok_shell_env("${HOOK/foo/'$X'}", {"HOOK": "/tmp/foo", "X": "BAR"})
            == "/tmp/$X"
        )
        assert (
            hook_install._expand_grok_shell_env("${HOOK%['$X']}", {"HOOK": "/tmp/endX", "X": "A-Z"})
            == "/tmp/end"
        )
        assert (
            hook_install._expand_grok_shell_env("${HOOK%['$X']}", {"HOOK": "/tmp/endB", "X": "A-Z"})
            == "/tmp/endB"
        )

    assert hook_install._expand_grok_shell_env('${HOOK%["-"]}', {"HOOK": '/tmp/hook"'}) == '/tmp/hook"'
    assert hook_install._expand_grok_shell_env('${HOOK%["-"]}', {"HOOK": "/tmp/hook-"}) == "/tmp/hook"

    # Unquoted $X compiles *, ?, quote-free brackets, and escapes;
    # unclosed [, leading ^, [=...=], trailing \, and >4096 preserve raw_ref;
    # double-quoted "$X" stays literal.
    assert hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "/a/b/c", "X": "/*"}) == "/a/b"
    assert hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "abcX", "X": "?"}) == "abc"
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "/a/b/c", "X": "/[a-z]*"})
        == "/a/b"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "/a/b/123", "X": "/[!a-z]*"})
        == "/a/b"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "/a/b/123", "X": "/[^a-z]*"})
        == "${HOOK%$X}"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "/a/b/c", "X": "/[[=Q=]]*"})
        == "${HOOK%$X}"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%${X}z]}", {"HOOK": "abcb", "X": "[a-"})
        == "${HOOK%${X}z]}"
    )
    assert hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "abc*", "X": r"\*"}) == "abc"
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "abc\\", "X": "\\"})
        == "${HOOK%$X}"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": 'abc"', "X": '["-"]'})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "abc-", "X": '["-"]'})
        == "abc-"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%$X}", {"HOOK": "abcx", "X": '["-"]'})
        == "abcx"
    )
    assert (
        hook_install._expand_grok_shell_env('${HOOK%"$X"}', {"HOOK": "/a/b/c", "X": "/*"})
        == "/a/b/c"
    )
    assert (
        hook_install._expand_grok_shell_env('${HOOK%"$X"}', {"HOOK": "/a/b/*", "X": "/*"})
        == "/a/b"
    )
    # Nested braced modifiers: plain ${S} and unevaluated defaults/alternates resolve cleanly,
    # while evaluated default/alternate operands preserve raw_ref.
    assert (
        hook_install._expand_grok_shell_env('${HOOK%${MISSING:-"X"}}', {"HOOK": "abcX"})
        == '${HOOK%${MISSING:-"X"}}'
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%${MISSING:-$(echo X)}}", {"HOOK": "abcX"})
        == "${HOOK%${MISSING:-$(echo X)}}"
    )
    assert hook_install._expand_grok_shell_env("${HOOK%${S}}", {"HOOK": "abcX", "S": "X"}) == "abc"
    assert (
        hook_install._expand_grok_shell_env('${HOOK%${S:-"Y"}}', {"HOOK": "abcX", "S": "X"})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%X${MISSING:+Y}}", {"HOOK": "abcX"})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%X${MISSING+Y}}", {"HOOK": "abcX"})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%X${S:+Y}}", {"HOOK": "abcX", "S": ""})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%X${S+Y}}", {"HOOK": "abcXY", "S": ""})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%X${S:+Y}}", {"HOOK": "abcXY", "S": "1"})
        == "abc"
    )
    assert (
        hook_install._expand_grok_shell_env("${EVENT%${MISSING:-X}}", {"EVENT": "endX"})
        == "end"
    )
    assert (
        hook_install._expand_grok_shell_env(
            "${HOOK%${MISSING:-/unused}}", {"HOOK": "/a/b/unused"},
        )
        == "/a/b"
    )
    assert (
        hook_install._expand_grok_shell_env(
            "${HOOK%${S:+/unused}}", {"HOOK": "/a/b/unused", "S": "1"},
        )
        == "/a/b"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK%${MISSING:-*}}", {"HOOK": "abcX"})
        == "${HOOK%${MISSING:-*}}"
    )
    assert (
        hook_install._expand_grok_shell_env("${HOOK/X${MISSING:+Y}/Z}", {"HOOK": "abcX"})
        == "abcZ"
    )
    assert (
        hook_install._expand_grok_shell_env('${HOOK/X/${MISSING:-"Y"}}', {"HOOK": "abcX"})
        == '${HOOK/X/${MISSING:-"Y"}}'
    )
    # Empty-value wildcard substitution preserves raw_ref (Bash 3.2 vs 5.3 diverge);
    # empty anchored /# and /% insert cleanly; & replacement preserves raw_ref;
    # length bound applies uniformly to literal substitution too.
    for expr in ("${HOOK/*/$X}", "${HOOK//*/*}", "${HOOK/#*/$X}", "${HOOK/%*/$X}"):
        assert hook_install._expand_grok_shell_env(expr, {"HOOK": "", "X": "REP"}) == expr
    assert hook_install._expand_grok_shell_env("${HOOK/?/$X}", {"HOOK": "", "X": "REP"}) == ""
    assert hook_install._expand_grok_shell_env("${HOOK/#/.sh}", {"HOOK": "foo"}) == ".shfoo"
    assert hook_install._expand_grok_shell_env("${HOOK/%/.sh}", {"HOOK": "foo"}) == "foo.sh"
    assert hook_install._expand_grok_shell_env("${HOOK/#/.sh}", {"HOOK": ""}) == ".sh"
    assert hook_install._expand_grok_shell_env("${HOOK/%/.sh}", {"HOOK": ""}) == ".sh"
    assert hook_install._expand_grok_shell_env("${HOOK/foo/&.sh}", {"HOOK": "foo"}) == "${HOOK/foo/&.sh}"
    assert (
        hook_install._expand_grok_shell_env("${HOOK/foo/bar}", {"HOOK": "a" * 4097})
        == "${HOOK/foo/bar}"
    )

    # Repeated and separated wildcards collapse and stay polynomial-time (no backtracking blowup).
    compiled_stars, stars_glob = hook_install._compile_shell_modifier_pattern("******Z")
    assert compiled_stars is not None and stars_glob
    assert compiled_stars.tokens == (("star", None), ("lit", "Z"))
    sample_path = "/Users/test/.cursor/hooks/tortoise-session-end.sh"
    t0 = time.perf_counter()
    assert hook_install._expand_grok_shell_env("${HOOK%%******Z}", {"HOOK": sample_path}) == sample_path
    assert (time.perf_counter() - t0) < 2.0
    t0 = time.perf_counter()
    assert hook_install._expand_grok_shell_env("${HOOK%%******sh}", {"HOOK": sample_path}) == ""
    assert (
        hook_install._expand_grok_shell_env("${HOOK%******sh}", {"HOOK": sample_path})
        == "/Users/test/.cursor/hooks/tortoise-session-end."
    )
    assert (time.perf_counter() - t0) < 2.0
    long_a = "a" * 4000
    sep_pat = "*a" * 15 + "*Z"
    t0 = time.perf_counter()
    assert hook_install._expand_grok_shell_env(f"${{HOOK%%{sep_pat}}}", {"HOOK": long_a}) == long_a
    assert hook_install._expand_grok_shell_env(f"${{HOOK//{sep_pat}/X}}", {"HOOK": long_a}) == long_a
    assert (time.perf_counter() - t0) < 2.0
