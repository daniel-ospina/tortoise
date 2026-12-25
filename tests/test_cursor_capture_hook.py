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
from pathlib import Path

import pytest

from tortoise import hook_install
from tortoise.capture_install import install_capture
from tortoise.hook_install import count_canonical_markers, read_hook_version

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "tortoise" / "cursor-hooks" / "session-end.sh"
SESSION_START_HOOK = (REPO_ROOT / "tortoise" / "cursor-hooks"
                      / "session-start.sh")
VERSION_MARKER = "# tortoise-hook-version: 13"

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

    Mutation: delete ``# tortoise-hook-version: 13`` from the shipped hook — the
    install then has no generation to compare and this REDs; give the two
    script files different numbers — ``contract_version`` collapses to ``None``
    and the generation pin REDs."""
    for path in (HOOK, SESSION_START_HOOK):
        text = path.read_text(encoding="utf-8")
        assert text.startswith(f"#!/usr/bin/env bash\n{VERSION_MARKER}\n"), (
            path, text[:120])
        assert read_hook_version(path) == 13, path
        assert count_canonical_markers(path) == 1, (
            "exactly one column-0 marker (an in-body mention is not a "
            f"declaration): {path}")
    assert hook_install.contract_version(
        hook_install.get_layout("cursor")) == 13, (
        "Cursor grades its seam as ONE generation — both scripts must agree")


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
    assert set(doc["hooks"]) == {"sessionStart", "sessionEnd"}, doc["hooks"]
    for event, name in (("sessionStart", "tortoise-session-start.sh"),
                        ("sessionEnd", "tortoise-session-end.sh")):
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
        "# tortoise-hook-version: 13", "# tortoise-hook-version: 3"))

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
            "SessionEnd": [{"hooks": [
                {"type": "command", "command": "/bin/other-end", "timeout": 0},
                {"type": "unknown"},
                {"type": "bogus", "command": "/x"},
            ]}],
        },
    }), encoding="utf-8")
    res_ok = install_capture("cursor", home=home_ok)
    assert res_ok.ok, res_ok.error
    merged = json.loads(grok_ok.read_text(encoding="utf-8"))
    assert merged["note"] == "keep"
    assert merged["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/bin/guard"
    assert merged["hooks"]["FutureCustomEvent"] == {"arbitrary": 123}
    assert merged["hooks"]["SessionEnd"][0]["hooks"] == [
        {"type": "command", "command": "/bin/other-end", "timeout": 0},
        {"type": "unknown"},
        {"type": "bogus", "command": "/x"},
    ]
    assert len(merged["hooks"]["SessionEnd"]) == 2
    assert hook_install.detect_install(home_ok / ".cursor", "cursor", home=home_ok) == []
    assert hook_install.upgrade_install(home_ok / ".cursor", "cursor", home=home_ok).ok
    assert remove_capture("cursor", home=home_ok).ok
    after_rm = json.loads(grok_ok.read_text(encoding="utf-8"))
    assert after_rm["hooks"]["FutureCustomEvent"] == {"arbitrary": 123}
    assert after_rm["hooks"]["SessionEnd"] == [
        {"hooks": [
            {"type": "command", "command": "/bin/other-end", "timeout": 0},
            {"type": "unknown"},
            {"type": "bogus", "command": "/x"},
        ]}
    ]

    # Invalid Grok shapes refuse BEFORE writing Cursor scripts or hooks.json,
    # and detect_install reports settings-unreadable-entry for every one.
    bad_docs = [
        {"hooks": {"SessionEnd": [{"command": "/flat"}]}},
        {"hooks": {"SessionEnd": {"hooks": []}}},
        {"hooks": {"SessionEnd": [{"matcher": 123, "hooks": []}]}},
        {"hooks": {"SessionEnd": [{"hooks": [{"type": 123, "command": "/x"}]}]}},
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


def test_grok_companion_17353_overlap_wrong_case_hardlink_shell_and_ledger(
    tmp_path, monkeypatch
):
    import threading
    import time

    from tortoise.capture_install import remove_capture

    layout = hook_install.get_layout("cursor")
    end_spec = next(s for s in layout.scripts if s.name == "tortoise-session-end.sh")

    # 1. P1 wrong-case TORTOISE.JSON with dormant foreign handler refuses rename
    #    across detect, install, and upgrade (never activates dormant Stop).
    h_wc = tmp_path / "wc-foreign"
    h_wc.mkdir()
    monkeypatch.setenv("HOME", str(h_wc))
    monkeypatch.delenv("GROK_HOME", raising=False)
    r_wc = h_wc / ".cursor"
    gp_wc = h_wc / ".grok" / "hooks" / "tortoise.json"
    gp_wc.parent.mkdir(parents=True)
    foreign_only = json.dumps({
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "/bin/foreign-stop"}]}],
        }
    })
    upper_wc = gp_wc.parent / "TORTOISE.JSON"
    upper_wc.write_text(foreign_only, encoding="utf-8")
    if hook_install._is_case_insensitive_fs(gp_wc):
        wc_findings = hook_install.detect_install(r_wc, "cursor", home=h_wc)
        assert any(
            f.kind == "settings-unreadable-entry"
            and f.blocking
            and hook_install.is_manual_fix(f.kind)
            for f in wc_findings
        ), wc_findings
        assert not any(f.kind == "settings-case-mismatch" for f in wc_findings), wc_findings
        assert not install_capture("cursor", home=h_wc).ok
        assert hook_install.upgrade_install(r_wc, "cursor", home=h_wc).refused is not None
        assert "TORTOISE.JSON" in os.listdir(gp_wc.parent)
        assert upper_wc.read_text(encoding="utf-8") == foreign_only

        # Wrong-case file holding ONLY our handlers still repairs, and dry-run
        # uses conditional "would rename" wording rather than past tense.
        h_wc_ours = tmp_path / "wc-ours"
        h_wc_ours.mkdir()
        monkeypatch.setenv("HOME", str(h_wc_ours))
        assert install_capture("cursor", home=h_wc_ours).ok
        r_wco = h_wc_ours / ".cursor"
        gp_wco = h_wc_ours / ".grok" / "hooks" / "tortoise.json"
        upper_wco = gp_wco.parent / "TORTOISE.JSON"
        os.rename(gp_wco, upper_wco)
        dry_wco = hook_install.upgrade_install(r_wco, "cursor", dry_run=True, home=h_wc_ours)
        assert dry_wco.ok and any("would rename" in a for a in dry_wco.actions), dry_wco.actions
        assert not any("settings: renamed" in a for a in dry_wco.actions), dry_wco.actions
        real_wco = hook_install.upgrade_install(r_wco, "cursor", home=h_wc_ours)
        assert real_wco.ok and any("settings: renamed" in a for a in real_wco.actions), real_wco.actions
        assert "tortoise.json" in os.listdir(gp_wco.parent)

    # Wrong-case foreign refusal with a non-discoverable name (uppercase .JSON)
    # via the real helper — exercises the case-sensitive-FS path too.
    h_wcm = tmp_path / "wc-foreign-mock"
    h_wcm.mkdir()
    monkeypatch.setenv("HOME", str(h_wcm))
    assert install_capture("cursor", home=h_wcm).ok
    r_wcm = h_wcm / ".cursor"
    gp_wcm = h_wcm / ".grok" / "hooks" / "tortoise.json"
    end_wcm = str(r_wcm / "hooks" / "tortoise-session-end.sh")
    start_wcm = str(r_wcm / "hooks" / "tortoise-session-start.sh")
    foreign_mixed = json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": end_wcm}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_wcm}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "/bin/foreign-stop"}]}],
        }
    })
    gp_wcm.write_text(foreign_mixed, encoding="utf-8")
    gp_wcm.rename(gp_wcm.parent / "TORTOISE.JSON")
    upper_wcm = gp_wcm.parent / "TORTOISE.JSON"
    wcm_findings = hook_install.detect_install(r_wcm, "cursor", home=h_wcm)
    assert any(
        f.kind == "settings-unreadable-entry"
        and f.blocking
        and hook_install.is_manual_fix(f.kind)
        for f in wcm_findings
    ), wcm_findings
    assert not any(f.kind == "settings-case-mismatch" for f in wcm_findings), wcm_findings
    assert hook_install.upgrade_install(r_wcm, "cursor", home=h_wcm).refused is not None
    assert not install_capture("cursor", home=h_wcm).ok
    assert not remove_capture("cursor", home=h_wcm, include_inject=True).ok
    assert upper_wcm.read_text(encoding="utf-8") == foreign_mixed

    # Wrong-case symlink and discoverable hard-link alias are refused on a
    # case-sensitive FS too (canonical path reads as absent).
    h_wsl = tmp_path / "wc-symlink"
    h_wsl.mkdir()
    monkeypatch.setenv("HOME", str(h_wsl))
    assert install_capture("cursor", home=h_wsl).ok
    r_wsl = h_wsl / ".cursor"
    gp_wsl = h_wsl / ".grok" / "hooks" / "tortoise.json"
    target_wsl = tmp_path / "dotfiles" / "tortoise.json"
    target_wsl.parent.mkdir()
    target_wsl.write_text(gp_wsl.read_text(encoding="utf-8"), encoding="utf-8")
    gp_wsl.unlink()
    os.symlink(target_wsl, gp_wsl.parent / "Tortoise.json")
    sl_findings = hook_install.detect_install(r_wsl, "cursor", home=h_wsl)
    assert any(
        f.kind == "symlinked-settings" and f.blocking for f in sl_findings
    ), sl_findings
    assert not install_capture("cursor", home=h_wsl).ok
    assert hook_install.upgrade_install(r_wsl, "cursor", home=h_wsl).refused is not None
    assert not remove_capture("cursor", home=h_wsl, include_inject=True).ok
    assert (gp_wsl.parent / "Tortoise.json").is_symlink()

    h_wdir = tmp_path / "wc-dir"
    h_wdir.mkdir()
    monkeypatch.setenv("HOME", str(h_wdir))
    assert install_capture("cursor", home=h_wdir).ok
    r_wdir = h_wdir / ".cursor"
    gp_wdir = h_wdir / ".grok" / "hooks" / "tortoise.json"
    gp_wdir.unlink()
    (gp_wdir.parent / "Tortoise.json").mkdir()
    dir_findings = hook_install.detect_install(r_wdir, "cursor", home=h_wdir)
    assert any(
        f.kind == "not-a-regular-file" and f.blocking for f in dir_findings
    ), dir_findings
    assert not install_capture("cursor", home=h_wdir).ok
    assert hook_install.upgrade_install(r_wdir, "cursor", home=h_wdir).refused is not None
    assert not remove_capture("cursor", home=h_wdir, include_inject=True).ok

    h_dup = tmp_path / "wc-duplicate"
    h_dup.mkdir()
    monkeypatch.setenv("HOME", str(h_dup))
    assert install_capture("cursor", home=h_dup).ok
    r_dup = h_dup / ".cursor"
    gp_dup = h_dup / ".grok" / "hooks" / "tortoise.json"
    orig_listdir = os.listdir
    with monkeypatch.context() as mp:
        if not hook_install._is_case_insensitive_fs(gp_dup):
            (gp_dup.parent / "Tortoise.json").write_text(
                gp_dup.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            # APFS cannot hold both tortoise.json and Tortoise.json at once.
            dup_dir = str(gp_dup.parent)
            mp.setattr(
                os,
                "listdir",
                lambda p=".": (
                    ["tortoise.json", "Tortoise.json"]
                    if os.fspath(p) == dup_dir
                    else orig_listdir(p)
                ),
            )
        dup_findings = hook_install.detect_install(r_dup, "cursor", home=h_dup)
        assert any(
            f.kind == "settings-unreadable-entry"
            and "case-variant" in f.detail
            and f.blocking
            and hook_install.is_manual_fix(f.kind)
            for f in dup_findings
        ), dup_findings
        assert not install_capture("cursor", home=h_dup).ok
        assert hook_install.upgrade_install(r_dup, "cursor", home=h_dup).refused is not None
        assert not remove_capture("cursor", home=h_dup, include_inject=True).ok

    # Round-3 #1 (P1): multiple wrong-case companions with canonical tortoise.json
    # absent must classify as duplicate (never single wrong_case) and refuse across
    # detect, install, upgrade, and remove without deleting scripts.
    h_mwc = tmp_path / "wc-multi-wrong"
    h_mwc.mkdir()
    monkeypatch.setenv("HOME", str(h_mwc))
    assert install_capture("cursor", home=h_mwc).ok
    r_mwc = h_mwc / ".cursor"
    gp_mwc = h_mwc / ".grok" / "hooks" / "tortoise.json"
    orig_cps = hook_install._companion_path_state
    with monkeypatch.context() as mp:
        if not hook_install._is_case_insensitive_fs(gp_mwc):
            body_mwc = gp_mwc.read_text(encoding="utf-8")
            gp_mwc.unlink()
            (gp_mwc.parent / "Tortoise.json").write_text(body_mwc, encoding="utf-8")
            (gp_mwc.parent / "TORTOISE.json").write_text(body_mwc, encoding="utf-8")
        else:
            mwc_dir = str(gp_mwc.parent)
            mp.setattr(
                os,
                "listdir",
                lambda p=".": (
                    ["Tortoise.json", "TORTOISE.json"]
                    if os.fspath(p) == mwc_dir
                    else orig_listdir(p)
                ),
            )
            mp.setattr(
                hook_install,
                "_companion_path_state",
                lambda cr, cp: (
                    ("absent", None)
                    if cp == gp_mwc
                    else orig_cps(cr, cp)
                ),
            )
        mwc_findings = hook_install.detect_install(r_mwc, "cursor", home=h_mwc)
        assert any(
            f.kind == "settings-unreadable-entry"
            and "case-variant" in f.detail
            and f.blocking
            and hook_install.is_manual_fix(f.kind)
            for f in mwc_findings
        ), mwc_findings
        assert not install_capture("cursor", home=h_mwc).ok
        assert hook_install.upgrade_install(r_mwc, "cursor", home=h_mwc).refused is not None
        assert not remove_capture("cursor", home=h_mwc, include_inject=True).ok
        assert (r_mwc / "hooks" / "tortoise-session-end.sh").is_file()

    h_whl = tmp_path / "wc-hardlink"
    h_whl.mkdir()
    monkeypatch.setenv("HOME", str(h_whl))
    assert install_capture("cursor", home=h_whl).ok
    r_whl = h_whl / ".cursor"
    gp_whl = h_whl / ".grok" / "hooks" / "tortoise.json"
    backup_whl = gp_whl.parent / "backup.json"
    os.link(gp_whl, backup_whl)
    gp_whl.rename(gp_whl.parent / "Tortoise.json")
    whl_findings = hook_install.detect_install(r_whl, "cursor", home=h_whl)
    assert any(
        f.kind == "settings-unreadable-entry" and "backup.json" in f.detail
        for f in whl_findings
    ), whl_findings
    assert not install_capture("cursor", home=h_whl).ok
    assert hook_install.upgrade_install(r_whl, "cursor", home=h_whl).refused is not None
    assert not remove_capture("cursor", home=h_whl, include_inject=True).ok

    # A symlinked candidate root holding a wrong-case companion must refuse
    # rather than treat the registration as absent and delete its scripts.
    import shutil
    h_wsr = tmp_path / "wc-symlink-root"
    h_wsr.mkdir()
    monkeypatch.setenv("HOME", str(h_wsr))
    assert install_capture("cursor", home=h_wsr).ok
    r_wsr = h_wsr / ".cursor"
    real_grok = tmp_path / "dotfiles-grok"
    (real_grok / "hooks").mkdir(parents=True)
    end_wsr = str(r_wsr / "hooks" / "tortoise-session-end.sh")
    gp_wsr = real_grok / "hooks" / "TORTOISE.JSON"
    gp_wsr.write_text(json.dumps({"hooks": {
        "SessionEnd": [{"hooks": [{"type": "command", "command": end_wsr}]}],
    }}), encoding="utf-8")
    shutil.rmtree(h_wsr / ".grok")
    (h_wsr / ".grok").symlink_to(real_grok)
    assert not remove_capture("cursor", home=h_wsr, include_inject=True).ok
    assert (r_wsr / "hooks" / "tortoise-session-end.sh").is_file()
    assert gp_wsr.is_file()

    # A wrong-case non-regular leaf is a blocking finding (false-PASS guard).
    h_wdir = tmp_path / "wc-dir-leaf"
    (h_wdir / ".grok" / "hooks" / "TORTOISE.JSON").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h_wdir))
    wd_findings = hook_install.detect_install(
        h_wdir / ".cursor", "cursor", home=h_wdir)
    assert any(
        f.kind == "not-a-regular-file" and f.blocking for f in wd_findings
    ), wd_findings

    # A corrupt/hard-linked lockfile or ledger is a blocking detect finding,
    # not a silent PASS while every repair path refuses.
    h_lkdet = tmp_path / "detect-hardlinked-lock"
    h_lkdet.mkdir()
    monkeypatch.setenv("HOME", str(h_lkdet))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-lkdet"))
    assert install_capture("cursor", home=h_lkdet).ok
    lock_lkdet = h_lkdet / hook_install.COMPANION_ROOTS_LOCK_RELPATH
    os.link(lock_lkdet, tmp_path / "lock-lkdet-alias")
    lkdet_findings = hook_install.detect_install(
        h_lkdet / ".cursor", "cursor", home=h_lkdet)
    assert any(
        f.blocking and "hard-link" in f.detail for f in lkdet_findings
    ), lkdet_findings
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Duplicate discoverable case-variants refuse; a dormant `.JSON` backup is
    # not a duplicate.
    if not hook_install._is_case_insensitive_fs(tmp_path):
        h_dup = tmp_path / "dup-case"
        h_dup.mkdir()
        monkeypatch.setenv("HOME", str(h_dup))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_dup).ok
        r_dup = h_dup / ".cursor"
        gp_dup = h_dup / ".grok" / "hooks" / "tortoise.json"
        gp_dup.rename(gp_dup.parent / "Tortoise.json")
        dup_payload = (gp_dup.parent / "Tortoise.json").read_text(encoding="utf-8")
        (gp_dup.parent / "TORTOISE.json").write_text(dup_payload, encoding="utf-8")
        dup_findings = hook_install.detect_install(r_dup, "cursor", home=h_dup)
        assert any(
            f.kind == "settings-unreadable-entry" and "case-variant" in f.detail
            for f in dup_findings
        ), dup_findings
        assert not install_capture("cursor", home=h_dup).ok
        assert hook_install.upgrade_install(r_dup, "cursor", home=h_dup).refused is not None
        assert not remove_capture("cursor", home=h_dup, include_inject=True).ok
        assert (r_dup / "hooks" / "tortoise-session-end.sh").is_file()

        h_dback = tmp_path / "dormant-backup"
        h_dback.mkdir()
        monkeypatch.setenv("HOME", str(h_dback))
        assert install_capture("cursor", home=h_dback).ok
        r_dback = h_dback / ".cursor"
        gp_dback = h_dback / ".grok" / "hooks" / "tortoise.json"
        (gp_dback.parent / "TORTOISE.JSON").write_text(
            gp_dback.read_text(encoding="utf-8"), encoding="utf-8")
        dback_findings = hook_install.detect_install(r_dback, "cursor", home=h_dback)
        assert not any(
            "case-variant" in f.detail or "non-canonical" in f.detail
            for f in dback_findings
        ), dback_findings
        assert hook_install.upgrade_install(r_dback, "cursor", home=h_dback).ok

    # 2. P2 discoverable sibling hard-link alias (backup.json) refuses across
    #    all four ops; non-discoverable temp names stay repairable.
    h_hl = tmp_path / "hl-sibling"
    h_hl.mkdir()
    monkeypatch.setenv("HOME", str(h_hl))
    assert install_capture("cursor", home=h_hl).ok
    r_hl = h_hl / ".cursor"
    gp_hl = h_hl / ".grok" / "hooks" / "tortoise.json"
    backup_hl = gp_hl.parent / "backup.json"
    os.link(gp_hl, backup_hl)
    hl_findings = hook_install.detect_install(r_hl, "cursor", home=h_hl)
    assert any(
        f.kind == "settings-unreadable-entry"
        and "backup.json" in f.detail
        and f.blocking
        and hook_install.is_manual_fix(f.kind)
        for f in hl_findings
    ), hl_findings
    assert not any(f.kind == "settings-hardlinked" for f in hl_findings), hl_findings
    assert not install_capture("cursor", home=h_hl).ok
    assert hook_install.upgrade_install(r_hl, "cursor", home=h_hl).refused is not None
    assert not remove_capture("cursor", home=h_hl, include_inject=True).ok
    assert (r_hl / "hooks" / "tortoise-session-end.sh").is_file()
    assert backup_hl.is_file()
    backup_hl.unlink()
    temp_hl = gp_hl.parent / "backup.json~"
    os.link(gp_hl, temp_hl)
    temp_findings = hook_install.detect_install(r_hl, "cursor", home=h_hl)
    assert any(f.kind == "settings-hardlinked" for f in temp_findings), temp_findings
    assert hook_install.upgrade_install(r_hl, "cursor", home=h_hl).ok
    assert gp_hl.stat().st_nlink == 1

    # Cross-root discoverable hard-link alias (custom $GROK_HOME linked into
    # ~/.grok/hooks/backup.json) refuses across detect, install, upgrade, and
    # remove (even after $GROK_HOME is unset).
    h_xr = tmp_path / "hl-cross-root"
    h_xr.mkdir()
    custom_xr = tmp_path / "custom-xr"
    monkeypatch.setenv("HOME", str(h_xr))
    monkeypatch.setenv("GROK_HOME", str(custom_xr))
    assert install_capture("cursor", home=h_xr).ok
    r_xr = h_xr / ".cursor"
    gp_xr = custom_xr / "hooks" / "tortoise.json"
    backup_xr = h_xr / ".grok" / "hooks" / "backup.json"
    backup_xr.parent.mkdir(parents=True)
    os.link(gp_xr, backup_xr)
    xr_findings = hook_install.detect_install(r_xr, "cursor", home=h_xr)
    assert any(
        f.kind == "settings-unreadable-entry"
        and "backup.json" in f.detail
        and f.blocking
        and hook_install.is_manual_fix(f.kind)
        for f in xr_findings
    ), xr_findings
    assert not any(f.kind == "settings-hardlinked" for f in xr_findings), xr_findings
    assert not install_capture("cursor", home=h_xr).ok
    assert hook_install.upgrade_install(r_xr, "cursor", home=h_xr).refused is not None
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert not remove_capture("cursor", home=h_xr, include_inject=True).ok
    assert (r_xr / "hooks" / "tortoise-session-end.sh").is_file()
    assert backup_xr.is_file()
    backup_xr.unlink()
    # Canonical tortoise.json hard-linked into ~/.grok/hooks/tortoise.json still
    # flags/refuses single-root detect/install/upgrade (removal clears both).
    canon_xr = h_xr / ".grok" / "hooks" / "tortoise.json"
    os.link(gp_xr, canon_xr)
    monkeypatch.setenv("GROK_HOME", str(custom_xr))
    canon_findings = hook_install.detect_install(r_xr, "cursor", home=h_xr)
    assert any(
        f.kind == "settings-unreadable-entry"
        and "tortoise.json" in f.detail
        and f.blocking
        for f in canon_findings
    ), canon_findings
    assert not install_capture("cursor", home=h_xr).ok
    assert hook_install.upgrade_install(r_xr, "cursor", home=h_xr).refused is not None
    canon_xr.unlink()
    # Unreadable extra Grok hooks dir while st_nlink > 1 fails closed.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ext_xr_hl = tmp_path / "ext-xr-hl"
        os.link(gp_xr, ext_xr_hl)
        canon_xr.parent.chmod(0o311)
        try:
            unr_findings = hook_install.detect_install(r_xr, "cursor", home=h_xr)
            assert any(
                f.kind == "settings-unreadable-entry"
                and "unreadable" in f.detail
                and f.blocking
                for f in unr_findings
            ), unr_findings
            assert not install_capture("cursor", home=h_xr).ok
            assert hook_install.upgrade_install(r_xr, "cursor", home=h_xr).refused is not None
            monkeypatch.delenv("GROK_HOME", raising=False)
            assert not remove_capture("cursor", home=h_xr, include_inject=True).ok
        finally:
            canon_xr.parent.chmod(0o755)
            ext_xr_hl.unlink()

    # Round-3 #2 (P2): cross-root hard-link checks fail closed when os.stat(extra_dir)
    # or os.lstat(cand) hits EACCES (0600 parent or 0444 hooks dir).
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        h_xr2 = tmp_path / "hl-cross-root-eacces"
        h_xr2.mkdir()
        custom_xr2 = tmp_path / "custom-xr2"
        monkeypatch.setenv("HOME", str(h_xr2))
        monkeypatch.setenv("GROK_HOME", str(custom_xr2))
        assert install_capture("cursor", home=h_xr2).ok
        r_xr2 = h_xr2 / ".cursor"
        gp_xr2 = custom_xr2 / "hooks" / "tortoise.json"
        alias_xr2 = h_xr2 / ".grok" / "hooks" / "alias.json"
        alias_xr2.parent.mkdir(parents=True)
        os.link(gp_xr2, alias_xr2)
        h_xr2_grok = h_xr2 / ".grok"
        h_xr2_grok.chmod(0o600)
        try:
            direct_unr = hook_install._companion_discoverable_hardlink_aliases(
                gp_xr2, extra_dirs=[h_xr2 / ".grok" / "hooks"],
            )
            assert any("unreadable" in a for a in direct_unr), direct_unr
            stat_findings = hook_install.detect_install(r_xr2, "cursor", home=h_xr2)
            assert any(
                f.kind == "settings-unreadable-entry"
                and "unreadable" in f.detail
                and f.blocking
                for f in stat_findings
            ), stat_findings
            assert not install_capture("cursor", home=h_xr2).ok
            assert hook_install.upgrade_install(r_xr2, "cursor", home=h_xr2).refused is not None
            monkeypatch.delenv("GROK_HOME", raising=False)
            assert not remove_capture("cursor", home=h_xr2, include_inject=True).ok
        finally:
            h_xr2_grok.chmod(0o755)
        monkeypatch.setenv("GROK_HOME", str(custom_xr2))
        alias_xr2.parent.chmod(0o444)
        try:
            lstat_findings = hook_install.detect_install(r_xr2, "cursor", home=h_xr2)
            assert any(
                f.kind == "settings-unreadable-entry"
                and "unreadable" in f.detail
                and f.blocking
                for f in lstat_findings
            ), lstat_findings
            assert not install_capture("cursor", home=h_xr2).ok
            assert hook_install.upgrade_install(r_xr2, "cursor", home=h_xr2).refused is not None
            monkeypatch.delenv("GROK_HOME", raising=False)
            assert not remove_capture("cursor", home=h_xr2, include_inject=True).ok
        finally:
            alias_xr2.parent.chmod(0o755)

    # Round-3 #3 (P2): a symlinked hooks directory holding a wrong-case
    # registration refuses removal instead of deleting scripts.
    h_shd = tmp_path / "wc-symlink-hooks-dir"
    h_shd.mkdir()
    monkeypatch.setenv("HOME", str(h_shd))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_shd).ok
    r_shd = h_shd / ".cursor"
    real_hooks_shd = tmp_path / "external-hooks-shd"
    shutil.move(str(h_shd / ".grok" / "hooks"), str(real_hooks_shd))
    (real_hooks_shd / "tortoise.json").rename(real_hooks_shd / "Tortoise.json")
    (h_shd / ".grok" / "hooks").symlink_to(real_hooks_shd)
    gp_shd_canon = h_shd / ".grok" / "hooks" / "tortoise.json"
    import errno
    orig_lstat = os.lstat
    with monkeypatch.context() as mp:
        if hook_install._is_case_insensitive_fs(real_hooks_shd):
            canon_str = str(gp_shd_canon)
            mp.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(FileNotFoundError(errno.ENOENT, "No such file", canon_str))
                    if os.fspath(p) == canon_str
                    else orig_lstat(p, *a, **kw)
                ),
            )
        assert not remove_capture("cursor", home=h_shd, include_inject=True).ok
        assert (r_shd / "hooks" / "tortoise-session-end.sh").is_file()
    h_shd_empty = tmp_path / "wc-symlink-hooks-empty"
    (h_shd_empty / ".grok").mkdir(parents=True)
    empty_hooks_shd = tmp_path / "empty-hooks-shd"
    empty_hooks_shd.mkdir()
    (h_shd_empty / ".grok" / "hooks").symlink_to(empty_hooks_shd)
    monkeypatch.setenv("HOME", str(h_shd_empty))
    res_shd_empty = remove_capture("cursor", home=h_shd_empty, include_inject=True)
    assert res_shd_empty.ok and not res_shd_empty.changed, res_shd_empty
    assert not (h_shd_empty / ".tortoise").exists()

    # Round-3 #4 (P2): ledger pruning keeps a root with a surviving wrong-case
    # injection registration after decoupled remove.
    h_pr = tmp_path / "ledger-prune-wrong-case"
    h_pr.mkdir()
    custom_pr = tmp_path / "custom-pr"
    monkeypatch.setenv("HOME", str(h_pr))
    monkeypatch.setenv("GROK_HOME", str(custom_pr))
    assert install_capture("cursor", home=h_pr).ok
    assert remove_capture("cursor", home=h_pr, include_inject=False).ok
    gp_pr = custom_pr / "hooks" / "tortoise.json"
    gp_pr_wc = custom_pr / "hooks" / "Tortoise.json"
    gp_pr.rename(gp_pr_wc)
    assert gp_pr_wc.is_file()
    with monkeypatch.context() as mp:
        if hook_install._is_case_insensitive_fs(gp_pr_wc):
            mp.setattr(
                hook_install,
                "_companion_path_state",
                lambda cr, cp: (
                    ("absent", None)
                    if cr == custom_pr
                    else orig_cps(cr, cp)
                ),
            )
        hook_install._prune_recorded_companion_roots(h_pr, layout.companion)
    ledger_pr = h_pr / hook_install.COMPANION_ROOTS_RELPATH
    assert ledger_pr.is_file()
    assert str(custom_pr) in json.loads(ledger_pr.read_text(encoding="utf-8"))["roots"]
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert remove_capture("cursor", home=h_pr, include_inject=True).ok
    assert not gp_pr_wc.exists()
    assert not ledger_pr.exists()

    # 3. P2 shell-local assignment, quoted glob modifier, cd/eval, PATH lookup,
    #    and octal literal rejection; workspace command with unrelated $TAG stays foreign.
    assert hook_install._expand_grok_shell_env('${HOOK%%"*"}', {"HOOK": "/a/b*"}) == "/a/b"
    assert hook_install._expand_grok_shell_env('${HOOK//*/Y}', {"HOOK": "abc"}) == "Y"
    assert hook_install._expand_grok_shell_env('${HOOK//*b/Y}', {"HOOK": "abcabc"}) == "Yc"
    assert hook_install._expand_grok_shell_env('${HOOK/#/X}', {"HOOK": "abc"}) == "Xabc"
    assert hook_install._expand_grok_shell_env('${HOOK/%/X}', {"HOOK": "abc"}) == "abcX"
    # Round-4 #3 (P2): empty-value glob replacement differs between macOS Bash 3.2
    # ("") and Linux Bash 5.2 (rep); anchored empty patterns return rep on both.
    assert hook_install._expand_grok_shell_env('${V//*/X}', {"V": ""}, empty_glob_replaces=False) == ""
    assert hook_install._expand_grok_shell_env('${V//*/X}', {"V": ""}, empty_glob_replaces=True) == "X"
    assert hook_install._expand_grok_shell_env('${V/#/X}', {"V": ""}, empty_glob_replaces=False) == "X"
    assert hook_install._expand_grok_shell_env('${V/%/X}', {"V": ""}, empty_glob_replaces=False) == "X"
    with pytest.raises(ValueError):
        hook_install._eval_shell_int("010", {})
    monkeypatch.delenv("HOOK", raising=False)
    for label, cmd, handler_env in (
        ("shell-local-var", 'D={hooks}; exec "$D/tortoise-session-end.sh"', None),
        ("quoted-glob-modifier", '${HOOK%%"*"}', lambda end: {"HOOK": end + "*"}),
        ("glob-replace-all-modifier", '${HOOK//*/{end}}', lambda end: {"HOOK": "anything"}),
        ("anchor-empty-prefix-modifier", '${HOOK/#//}', lambda end: {"HOOK": end.lstrip("/")}),
        ("parent-glob-rel-script", "exec {home}/.cursor/hook?/tortoise-session-end.sh", None),
        ("parent-brace-rel-script",
         "exec {home}/.cursor/{hooks,other}/tortoise-session-end.sh", None),
        ("parent-glob-exact-leaf", "exec ~/.cursor/hoo?s/tortoise-session-end.sh", None),
        ("parent-dot-leaf-glob", "exec ~/.cursor/./hooks/tortoise-session-en?.sh", None),
        ("parent-glob-leaf-glob", "exec ~/.cursor/hoo?s/tortoise-session-en?.sh", None),
        ("cd-rel-leaf-glob", "cd {home}/.cursor; ./hooks/tortoise-session-en?.sh", None),
        ("ifs-hidden-cd",
         "cd${IFS}$HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("ifs-modifier-cd",
         "cd${IFS%?}$HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("ifs-slice-cd",
         "cd${IFS:0:1}$HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("ifs-modifier-path",
         "exec${IFS%?}tortoise-session-end.sh",
         lambda end: {"PATH": str(Path(end).parent)}),
        ("for-loop-bound-var",
         "for p in .cursor/hooks/tortoise-session-end.sh; do exec \"$HOME/$p\"; done",
         None),
        ("nested-for-bound-var",
         "for d in .cursor/hooks; do for f in tortoise-session-end.sh; "
         "do exec \"$HOME/$d/$f\"; done; done", None),
        ("read-bound-var",
         "read p <<< .cursor/hooks/tortoise-session-end.sh; exec \"$HOME/$p\"",
         None),
        ("default-assign-var",
         ": ${p:=.cursor/hooks/tortoise-session-end.sh}; exec \"$HOME/$p\"",
         None),
        ("param-transform-suffix",
         "exec \"${HOOK@Q}-end.sh\"",
         lambda end: {"HOOK": end[:-len("-end.sh")]}),
        ("find-name-exec",
         "find ~/.cursor/hooks -name tortoise-session-end.sh -exec {} \\;",
         None),
        ("find-ancestor-home",
         "find ~ -type f -exec sh {} \\;", None),
        ("find-pwd-workspace-root",
         "find \"$PWD\" -name \"*.sh\" -exec {} \\;", None),
        ("find-claude-project-dir",
         "find \"$CLAUDE_PROJECT_DIR\" -name \"*.sh\" -exec {} \\;", None),
        ("printf-pipe-sh-reassembly",
         "printf '%s%s\\\\n' ~/.cursor/hooks/ tortoise-session-end.sh | sh", None),
        ("printf-split-leaf",
         "printf '%s%s\\\\n' ~/.cursor/hooks/tortoise- session-end.sh | sh", None),
        ("printf-split-leaf-dash",
         "printf '%s-%s\\\\n' ~/.cursor/hooks/tortoise-session end.sh | sh", None),
        ("cmdsub-reassembly",
         "bash \"$(printf '%s%s' '$HOME/.cursor/hooks/tortoise-' session-end.sh)\"",
         None),
        ("procsub-reassembly",
         "bash <(printf '%s%s' '$HOME/.cursor/hooks/tortoise-' session-end.sh)",
         None),
        ("cmdsub-adjacent",
         "bash -c \"$(printf %s '$HOME/.cursor/hooks/tortoise-')"
         "$(printf %s session-end.sh)\"", None),
        ("cmdsub-literal-suffix",
         "exec \"$(echo '$HOME/.cursor/hooks/tortoise-session-en')d.sh\"", None),
        ("bracket-dot-parent",
         "exec ~/[.]cursor/hooks/tortoise-session-end.sh", None),
        ("cmdsub-subwindow",
         "exec \"$(printf %s \"$HOME\")/.cursor/hooks/$(printf %s tortoi)"
         "$(printf %s se-sess)$(printf %s ion-end)$(printf %s .sh)\"", None),
        ("tiny-cmdsub",
         "exec $HOME$(printf %s /.)$(printf %s cu)$(printf %s rs)$(printf %s or)"
         "$(printf %s /h)$(printf %s oo)$(printf %s ks)$(printf %s /t)"
         "$(printf %s or)$(printf %s to)$(printf %s is)$(printf %s e-)"
         "$(printf %s se)$(printf %s ss)$(printf %s io)$(printf %s n-)"
         "$(printf %s en)$(printf %s d.)$(printf %s sh)", None),
        ("find-pipe-xargs",
         "find ~/.cursor/hooks -type f -name tortoise-session-end.sh | xargs sh",
         None),
        ("tilde-plus-cwd",
         "exec ~+/../../.cursor/hooks/tortoise-session-end.sh", None),
        ("relative-home-tilde",
         "exec ~/.cursor/hooks/tortoise-session-end.sh",
         lambda end: {"HOME": "../.."}),
        ("relative-path-entry",
         "exec tortoise-session-end.sh",
         lambda end: {"PATH": "../../.cursor/hooks"}),
        ("extglob-leaf",
         "exec ~/.cursor/hooks/tortoise-session-end.@(sh)", None),
        ("extglob-bash-O",
         "bash -O extglob -c 'exec ~/.cursor/hooks/tortoise-session-end.@(sh)'",
         None),
        ("extglob-parent",
         "exec ~/.curs@(or)/hooks/tortoise-session-end.sh", None),
        ("extglob-hidden-parent",
         "bash -O extglob -c 'exec ~/@(.cursor)/hooks/tortoise-session-end.sh'",
         None),
        ("extglob-hidden-parent-alt",
         "bash -O extglob -c 'exec ~/@(x|.cursor)/hooks/tortoise-session-en?.sh'",
         None),
        ("pwd-relative-cwd",
         "exec \"$PWD/../../.cursor/hooks/tortoise-session-end.sh\"", None),
        ("wrapped-ansic-timeout",
         "timeout 5 bash -c \"$'/tmp/h/.cursor/hooks/tortoise-session-en\\x64.sh'\"",
         None),
        ("wrapped-ansic-bash-O",
         "bash -O extglob -c \"$'/tmp/h/.cursor/hooks/tortoise-session-en\\x64.sh'\"",
         None),
        ("wrapped-ansic-nohup",
         "nohup bash -c \"$'/tmp/h/.cursor/hooks/tortoise-session-en\\x64.sh'\" "
         ">/dev/null 2>&1", None),
        ("pwd-default-param",
         "exec \"${PWD:-/nope}/.cursor/hooks/tortoise-session-end.sh\"", None),
        ("workspace-root-hooks",
         "exec \"$CLAUDE_PROJECT_DIR/.cursor/hooks/tortoise-session-end.sh\"",
         None),
        ("ansic-piped-to-shell",
         "printf '%s\\n' \"$'/tmp/h/.cursor/hooks/tortoise-session-en\\x64.sh'\" | bash",
         None),
        ("ansic-short-u",
         "$'/tmp/h/.cursor/hooks/tortoise-session-en\\u64.sh'", None),
        ("workspace-root-dotdot",
         "exec \"$CLAUDE_PROJECT_DIR/.cursor/hooks/../hooks/"
         "tortoise-session-end.sh\"", None),
        ("pwd-bare-script",
         "exec $PWD/tortoise-session-end.sh", None),
        ("ifs-hidden-pushd",
         "pushd${IFS}$HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("brace-expanded-cd",
         "{cd,-P} $HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("ansic-quoted-cd",
         "$'\\x63\\x64' $HOME/.cursor; ./hooks/tortoise-session-end.sh", None),
        ("pushd-rel-leaf-glob", "pushd {home}/.cursor; ./hooks/tortoise-*.sh", None),
        ("parent-brace-leaf-glob",
         "exec {home}/.cursor/{hooks,other}/tortoise-session-en?.sh", None),
        ("underscore-special-param",
         ': {hooks}/tortoise-session; exec "$_-end.sh"', None),
        ("eval-script", 'eval "{end}"', None),
        ("cd-rel-script", "cd {hooks}; ./tortoise-session-end.sh", None),
        ("subshell-cd", "(cd {hooks} && ./tortoise-session-end.sh)", None),
        ("quoted-cd-rel-script", "sh -c 'cd {hooks} && ./tortoise-session-end.sh'", None),
        ("paren-eval-rel-script", "(eval ./tortoise-session-end.sh)", None),
        ("env-c-rel-script", "/usr/bin/env -C {hooks} ./tortoise-session-end.sh", None),
        ("paren-assign-rel-script",
         '(S=tortoise-session-end; exec "$HOME/.cursor/hooks/$S.sh")', None),
        ("special-param-rel-script",
         'printf %s "$1"; ./tortoise-session-end.sh', None),
        ("assembled-stem-rel-script",
         'S=session-end; exec "$HOME/.cursor/hooks/tortoise-$S.sh"', None),
        ("plus-assign-rel-script",
         'S+=tortoise-session-end; exec "$HOME/.cursor/hooks/$S.sh"', None),
        ("ifs-cd-rel-script", 'cd${IFS}{hooks}; ./tortoise-session-end.sh', None),
        ("glob-q-rel-script", "exec {hooks}/tortoise-session-en?.sh", None),
        ("brace-rel-script",
         "exec {hooks}/{tortoise-session-end,tortoise-session-start}.sh", None),
        ("tilde-glob-rel-script",
         "exec ~/.cursor/hooks/tortoise-session-en?.sh", None),
        ("tilde-brace-rel-script",
         "exec ~/.cursor/hooks/{tortoise-session-end,tortoise-session-start}.sh",
         None),
        ("tilde-double-slash", "exec ~//.cursor/hooks/tortoise-session-en?.sh", None),
        ("home-double-slash",
         "exec $HOME//.cursor/hooks/tortoise-session-en?.sh", None),
        ("path-bare-script", "exec tortoise-session-end.sh", lambda end: {"PATH": str(Path(end).parent)}),
        ("path-param-bare-script",
         "exec tortoise-${UNSET}session-end.sh", lambda end: {"PATH": str(Path(end).parent)}),
        ("path-brace-bare-script",
         "exec tortoise-session-{end,foo}.sh", lambda end: {"PATH": str(Path(end).parent)}),
        ("path-modifier-bare", "${HOOK:-tortoise-session-end.sh}", lambda end: {"PATH": str(Path(end).parent)}),
        ("octal-substr", "${HOOK:0:010}", lambda end: {"HOOK": end}),
        ("env-expanded-cd", "$LAUNCH", lambda end: {"LAUNCH": f"cd {Path(end).parent}; ./tortoise-session-end.sh"}),
        ("env-expanded-unresolved", "$LAUNCH", lambda end: {"LAUNCH": "${HOOK@Q}", "HOOK": end}),
        ("var-octal-substr", "${HOOK:OFFSET}", lambda end: {"HOOK": f"12345678{end}", "OFFSET": "010"}),
        ("posix-bracket-class", 'exec "${HOOK%[[:digit:]]}"', lambda end: {"HOOK": f"{end}1"}),
        ("caret-bracket-literal", 'exec "${HOOK%[^x]}"', lambda end: {"HOOK": f"{end}x"}),
        ("caret-bracket-negated-macos", 'exec "${HOOK%[^x]}"', lambda end: {"HOOK": f"{end}y"}),
        ("local-assign-stem-split",
         'A={hooks}/tortoise-session; $A-end.sh', None),
        ("local-assign-braced-split",
         'B={hooks}/tortoise-session; ${B}-end.sh', None),
        ("local-assign-reassigned-after",
         'S=session; "$HOME"/.cursor/hooks/tortoise-$S-end.sh; S=other', None),
        ("local-assign-reassigned-path",
         'S=session; exec tortoise-$S-end.sh; S=other', lambda end: {"PATH": str(Path(end).parent)}),
        ("local-assign-branch-path",
         'if true; then S=session; else S=other; fi; exec tortoise-$S-end.sh',
         lambda end: {"PATH": str(Path(end).parent)}),
        ("quoted-cd-word-rel-script",
         'c"d {hooks}; ./tortoise-session-end.sh', None),
    ):
        h_sh = tmp_path / f"sh-{label}"
        h_sh.mkdir()
        monkeypatch.setenv("HOME", str(h_sh))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_sh).ok
        r_sh = h_sh / ".cursor"
        gp_sh = h_sh / ".grok" / "hooks" / "tortoise.json"
        end_sh = str(r_sh / "hooks" / "tortoise-session-end.sh")
        start_sh = str(r_sh / "hooks" / "tortoise-session-start.sh")
        cursor_before = (r_sh / "hooks.json").read_text(encoding="utf-8")
        handler: dict = {
            "type": "command",
            "command": (
                cmd.replace("{hooks}", str(r_sh / "hooks"))
                .replace("{end}", end_sh)
                .replace("{home}", str(h_sh))
            ),
        }
        if handler_env is not None:
            handler["env"] = handler_env(end_sh)
        raw_sh = json.dumps({
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": end_sh}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": start_sh}]}],
                "Stop": [{"hooks": [handler]}],
            }
        })
        gp_sh.write_text(raw_sh, encoding="utf-8")
        sh_findings = hook_install.detect_install(r_sh, "cursor", home=h_sh)
        assert any(
            f.kind == "settings-unreadable-entry"
            and f.blocking
            and hook_install.is_manual_fix(f.kind)
            for f in sh_findings
        ), (label, sh_findings)
        assert hook_install.upgrade_install(r_sh, "cursor", home=h_sh).refused is not None, label
        assert not install_capture("cursor", home=h_sh).ok, label
        assert not remove_capture("cursor", home=h_sh).ok, label
        assert gp_sh.read_text(encoding="utf-8") == raw_sh
        assert (r_sh / "hooks.json").read_text(encoding="utf-8") == cursor_before
        assert (r_sh / "hooks" / "tortoise-session-end.sh").is_file()

    h_ws = tmp_path / "ws-tag"
    h_ws.mkdir()
    r_ws = h_ws / ".cursor"
    expected_ws = hook_install._companion_spec_command(layout, end_spec, r_ws)
    assert hook_install._classify_companion_handler_command(
        "$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh --tag $UNSET_TAG",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"
    root_home = Path(os.path.expanduser("~root"))
    r_user = root_home / ".cursor"
    expected_user = hook_install._companion_spec_command(layout, end_spec, r_user)
    assert hook_install._classify_companion_handler_command(
        f"~{root_home.name}/.cursor/hooks/tortoise-session-end.sh",
        expected_user,
        end_spec,
        layout,
        r_user,
        source_dir=r_user.parent / ".grok" / "hooks",
    ) == "ambiguous"
    for foreign_cmd in (
        'cd "$HOME" && ls',
        'cd "${HOME}" && ls',
        'echo "$FOO/$BAR"',
        'echo "$(date)"',
        'eval "$(ssh-agent -s)"',
        'exec /opt/foreign/$SCRIPT',
        'exec /opt/foreign/audit-$(date).sh',
        "printf $'%s\\n' done",
    ):
        assert hook_install._classify_companion_handler_command(
            foreign_cmd,
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "foreign", foreign_cmd
    assert hook_install._classify_companion_handler_command(
        f"exec {r_ws / 'hooks'}/audit-{{1..3}}.sh",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"
    encoded_script = "".join(
        f"\\x{ord(ch):02x}"
        for ch in str(r_ws / "hooks" / "tortoise-session-end.sh")
    )
    assert hook_install._classify_companion_handler_command(
        f"$'{encoded_script}'",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        source_dir=h_ws / ".grok" / "hooks",
    ) == "ambiguous"
    h_deep = tmp_path / "deep-brace"
    (h_deep / ".grok" / "hooks").mkdir(parents=True)
    deep_cmd = "{a," * 1000 + "x" + "}" * 1000
    (h_deep / ".grok" / "hooks" / "tortoise.json").write_text(json.dumps({
        "hooks": {"Stop": [{"hooks": [{
            "type": "command", "command": deep_cmd,
        }]}]},
    }), encoding="utf-8")
    deep_findings = hook_install.detect_install(
        h_deep / ".cursor", "cursor", home=h_deep)
    assert isinstance(deep_findings, list)
    assert hook_install.upgrade_install(
        h_deep / ".cursor", "cursor", home=h_deep).harness == "cursor"
    assert hook_install._classify_companion_handler_command(
        "sh -c \"$'\\x63\\x64' ~/.cursor; ./hooks/tortoise-session-end.sh\"",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        source_dir=h_ws / ".grok" / "hooks",
    ) == "ambiguous"
    # Round-6 #4 (P2): quoted `$'` is not an ANSI-C quote opener.
    for ansic_foreign in (
        "grep 'abc$' /tmp/file",
        "sh -c \"grep 'abc$' /tmp/file\"",
        "echo \\$'hi",
    ):
        assert hook_install._classify_companion_handler_command(
            ansic_foreign,
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "foreign", ansic_foreign

    # Direct bare command without shell metachars (including `$S` expanding to
    # a bare command per upstream config.rs:654-659 + runner_command.rs:141-196)
    # resolves relative to source_dir, never PATH.
    assert hook_install._classify_companion_handler_command(
        "tortoise-session-end.sh",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        handler_env={"PATH": str(r_ws / "hooks")},
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"
    assert hook_install._classify_companion_handler_command(
        "$S",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        handler_env={"S": "tortoise-session-end.sh", "PATH": str(r_ws / "hooks")},
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"

    # Round-3 #5 (P2): quoted bare script name on process PATH is ambiguous;
    # unrelated quoted tool, reassigned non-script var, and non-script caret
    # glob stay foreign.
    with monkeypatch.context() as mp:
        mp.setenv("PATH", f"{r_ws / 'hooks'}{os.pathsep}{os.environ.get('PATH', '')}")
        mp.delenv("S", raising=False)
        assert hook_install._classify_companion_handler_command(
            'exec tortoise-"session"-end.sh',
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "ambiguous"
        assert hook_install._classify_companion_handler_command(
            'exec other-"tool".sh',
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "foreign"
        # Round-4 #2 (P2) + process-PATH killer for local reassignment overwrite.
        assert hook_install._classify_companion_handler_command(
            "S=sessionX; exec tortoise-${S%X}-end.sh",
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "ambiguous"
        assert hook_install._classify_companion_handler_command(
            "S=session; exec tortoise-$S-end.sh; S=other",
            expected_ws,
            end_spec,
            layout,
            r_ws,
            source_dir=h_ws / ".grok" / "hooks",
        ) == "ambiguous"
        # Round-4 #3 (P2): empty-value glob replacement on macOS Bash 3.2.
        for empty_expr in ("${V/*/X}", "${V//*/X}", "${V/#*/X}", "${V/%*/X}"):
            assert hook_install._classify_companion_handler_command(
                f"exec tortoise-sess{empty_expr}ion-end.sh",
                expected_ws,
                end_spec,
                layout,
                r_ws,
                handler_env={"V": ""},
                source_dir=h_ws / ".grok" / "hooks",
            ) == "ambiguous", empty_expr
        assert hook_install._classify_companion_handler_command(
            "exec /usr/local/bin/my-${V//*/X}tool",
            expected_ws,
            end_spec,
            layout,
            r_ws,
            handler_env={"V": ""},
            source_dir=h_ws / ".grok" / "hooks",
        ) == "foreign"
    assert hook_install._classify_companion_handler_command(
        "S=foo; echo $S; S=bar",
        expected_ws,
        end_spec,
        layout,
        r_ws,
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"
    assert hook_install._classify_companion_handler_command(
        'exec "${OTHER%[^x]}"',
        expected_ws,
        end_spec,
        layout,
        r_ws,
        handler_env={"OTHER": "/usr/local/bin/tooly"},
        source_dir=h_ws / ".grok" / "hooks",
    ) == "foreign"

    # Mixed-case TORTOISE.json (lowercase '.json') is already discoverable by
    # Grok Build, so foreign handlers do not block normalizing its name.
    h_wcm_ok = tmp_path / "wc-mixed-discoverable"
    h_wcm_ok.mkdir()
    monkeypatch.setenv("HOME", str(h_wcm_ok))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_wcm_ok).ok
    r_wcmo = h_wcm_ok / ".cursor"
    gp_wcmo = h_wcm_ok / ".grok" / "hooks" / "tortoise.json"
    end_wcmo = str(r_wcmo / "hooks" / "tortoise-session-end.sh")
    start_wcmo = str(r_wcmo / "hooks" / "tortoise-session-start.sh")
    mixed_disc = json.dumps({
        "hooks": {
            "SessionEnd": [{"hooks": [{"type": "command", "command": end_wcmo}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": start_wcmo}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "/bin/foreign-stop"}]}],
        }
    })
    gp_wcmo.write_text(mixed_disc, encoding="utf-8")
    gp_wcmo.rename(gp_wcmo.parent / "TORTOISE.json")
    wcmo_findings = hook_install.detect_install(r_wcmo, "cursor", home=h_wcm_ok)
    assert any(f.kind == "settings-case-mismatch" for f in wcmo_findings), wcmo_findings
    assert not any(f.kind == "settings-unreadable-entry" for f in wcmo_findings), wcmo_findings
    assert install_capture("cursor", home=h_wcm_ok).ok
    wcmo_hooks = json.loads(gp_wcmo.read_text(encoding="utf-8"))["hooks"]
    assert "Stop" in wcmo_hooks
    assert "SessionEnd" in wcmo_hooks and "SessionStart" in wcmo_hooks
    gp_wcmo.rename(gp_wcmo.parent / "TORTOISE.json")
    assert hook_install.upgrade_install(r_wcmo, "cursor", home=h_wcm_ok).ok
    wcmo_hooks = json.loads(gp_wcmo.read_text(encoding="utf-8"))["hooks"]
    assert "Stop" in wcmo_hooks
    assert "SessionEnd" in wcmo_hooks and "SessionStart" in wcmo_hooks

    # Round-1 #2 (P1): missing os.fchmod (Windows) does not raise AttributeError.
    h_win = tmp_path / "ledger-no-fchmod"
    h_win.mkdir()
    custom_win = tmp_path / "custom-no-fchmod"
    monkeypatch.setenv("HOME", str(h_win))
    monkeypatch.setenv("GROK_HOME", str(custom_win))
    with monkeypatch.context() as mp:
        mp.delattr(os, "fchmod", raising=False)
        assert install_capture("cursor", home=h_win).ok
        (h_win / hook_install.COMPANION_ROOTS_RELPATH).unlink()
        assert hook_install.upgrade_install(h_win / ".cursor", "cursor", home=h_win).ok
    assert (h_win / hook_install.COMPANION_ROOTS_RELPATH).is_file()

    # Round-1 #4 (P2): hard-linked lockfile refuses without changing alias mode.
    h_lk_hl = tmp_path / "ledger-lock-hardlink"
    (h_lk_hl / ".tortoise").mkdir(parents=True)
    alias_lk = tmp_path / "lock-alias-target"
    alias_lk.write_text("keep", encoding="utf-8")
    alias_lk.chmod(0o755)
    os.link(alias_lk, h_lk_hl / hook_install.COMPANION_ROOTS_LOCK_RELPATH)
    monkeypatch.setenv("HOME", str(h_lk_hl))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-lk-hl"))
    assert not install_capture("cursor", home=h_lk_hl, dry_run=True).ok
    assert not install_capture("cursor", home=h_lk_hl).ok
    assert hook_install.upgrade_install(h_lk_hl / ".cursor", "cursor", home=h_lk_hl).refused is not None
    assert (alias_lk.stat().st_mode & 0o777) == 0o755

    # Round-1 #9 (P2): read-only 0400 lockfile refuses during dry-run with zero dirs created.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        h_lk_ro = tmp_path / "ledger-lock-ro"
        (h_lk_ro / ".tortoise").mkdir(parents=True)
        ro_lock = h_lk_ro / hook_install.COMPANION_ROOTS_LOCK_RELPATH
        ro_lock.write_text("", encoding="utf-8")
        ro_lock.chmod(0o400)
        custom_ro_lk = tmp_path / "custom-lk-ro"
        try:
            monkeypatch.setenv("HOME", str(h_lk_ro))
            monkeypatch.setenv("GROK_HOME", str(custom_ro_lk))
            assert not install_capture("cursor", home=h_lk_ro, dry_run=True).ok
            assert not install_capture("cursor", home=h_lk_ro).ok
            assert not (h_lk_ro / ".cursor").exists()
            assert not custom_ro_lk.exists()
        finally:
            ro_lock.chmod(0o600)

        # Round-2 #7 (P2): deleted lockfile inside read-only .tortoise refuses
        # during dry-run even when the custom root is already recorded.
        h_lk_miss = tmp_path / "ledger-lock-missing-ro"
        h_lk_miss.mkdir()
        custom_lk_miss = tmp_path / "custom-lk-miss"
        monkeypatch.setenv("HOME", str(h_lk_miss))
        monkeypatch.setenv("GROK_HOME", str(custom_lk_miss))
        assert install_capture("cursor", home=h_lk_miss).ok
        (h_lk_miss / hook_install.COMPANION_ROOTS_LOCK_RELPATH).unlink()
        (h_lk_miss / ".tortoise").chmod(0o555)
        try:
            assert not install_capture("cursor", home=h_lk_miss, dry_run=True).ok
            assert hook_install.upgrade_install(
                h_lk_miss / ".cursor", "cursor", dry_run=True, home=h_lk_miss,
            ).refused is not None
            needs_rec, rec_err = hook_install._preflight_record_companion_root(
                h_lk_miss, custom_lk_miss, h_lk_miss / ".grok",
            )
            assert not needs_rec and rec_err is not None and "grok-companion-roots.json" in rec_err
        finally:
            (h_lk_miss / ".tortoise").chmod(0o755)

    # Round-1 #1 + Round-2 #1 (P1): concurrent install + remove serializes across
    # ledger update and companion publication with no second masking removal.
    h_tx = tmp_path / "ledger-tx-race"
    h_tx.mkdir()
    custom_tx = tmp_path / "custom-tx"
    orig_rec = hook_install._record_companion_root
    rec_done = threading.Event()
    rm_results: list[object] = []
    inst_results: list[object] = []

    def paused_rec(home_p: Path, comp_r: Path, def_r: Path | None) -> tuple[bool, str | None]:
        res = orig_rec(home_p, comp_r, def_r)
        if comp_r == custom_tx and not rec_done.is_set():
            rec_done.set()
            time.sleep(0.2)
        return res

    def tx_install() -> None:
        inst_results.append(install_capture("cursor", home=h_tx))

    def tx_remove() -> None:
        assert rec_done.wait(timeout=5)
        rm_results.append(remove_capture("cursor", home=h_tx, include_inject=True))

    monkeypatch.setenv("HOME", str(h_tx))
    monkeypatch.setenv("GROK_HOME", str(custom_tx))
    with monkeypatch.context() as mp:
        mp.setattr(hook_install, "_record_companion_root", paused_rec)
        ti = threading.Thread(target=tx_install)
        tr = threading.Thread(target=tx_remove)
        ti.start()
        tr.start()
        ti.join(timeout=10)
        tr.join(timeout=10)
    assert len(inst_results) == 1 and inst_results[0].ok, inst_results
    assert len(rm_results) == 1 and rm_results[0].ok, rm_results
    assert not (custom_tx / "hooks" / "tortoise.json").exists()
    assert not (h_tx / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    tx_hooks_json = h_tx / ".cursor" / "hooks.json"
    assert not tx_hooks_json.exists() or "tortoise-session-end.sh" not in tx_hooks_json.read_text(encoding="utf-8")
    assert not (h_tx / hook_install.COMPANION_ROOTS_RELPATH).exists()

    # Round-2 #1b (P1): concurrent upgrade + remove serializes across ledger
    # update and companion publication with no second masking removal.
    h_up_tx = tmp_path / "ledger-up-tx-race"
    h_up_tx.mkdir()
    custom_up_tx = tmp_path / "custom-up-tx"
    monkeypatch.setenv("HOME", str(h_up_tx))
    monkeypatch.setenv("GROK_HOME", str(custom_up_tx))
    assert install_capture("cursor", home=h_up_tx).ok
    (h_up_tx / hook_install.COMPANION_ROOTS_RELPATH).unlink()
    (custom_up_tx / "hooks" / "tortoise.json").unlink()
    up_rec_done = threading.Event()
    up_results: list[object] = []
    up_rm_results: list[object] = []

    def paused_up_rec(home_p: Path, comp_r: Path, def_r: Path | None) -> tuple[bool, str | None]:
        res = orig_rec(home_p, comp_r, def_r)
        if comp_r == custom_up_tx and not up_rec_done.is_set():
            up_rec_done.set()
            time.sleep(0.2)
        return res

    def tx_upgrade() -> None:
        up_results.append(hook_install.upgrade_install(h_up_tx / ".cursor", "cursor", home=h_up_tx))

    def tx_up_remove() -> None:
        assert up_rec_done.wait(timeout=5)
        up_rm_results.append(remove_capture("cursor", home=h_up_tx, include_inject=True))

    with monkeypatch.context() as mp:
        mp.setattr(hook_install, "_record_companion_root", paused_up_rec)
        tu = threading.Thread(target=tx_upgrade)
        tur = threading.Thread(target=tx_up_remove)
        tu.start()
        tur.start()
        tu.join(timeout=10)
        tur.join(timeout=10)
    assert len(up_results) == 1 and up_results[0].ok, up_results
    assert len(up_rm_results) == 1 and up_rm_results[0].ok, up_rm_results
    assert not (custom_up_tx / "hooks" / "tortoise.json").exists()
    assert not (h_up_tx / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    up_tx_hooks_json = h_up_tx / ".cursor" / "hooks.json"
    assert not up_tx_hooks_json.exists() or "tortoise-session-end.sh" not in up_tx_hooks_json.read_text(encoding="utf-8")
    assert not (h_up_tx / hook_install.COMPANION_ROOTS_RELPATH).exists()

    # Round-2 #2 (P1): removal when legacy script is present but .tortoise/ledger/
    # lockfile do not exist yet still locks before deleting scripts so a racing
    # install cannot end up half-deleted.
    import tortoise.capture_install as _cap_mod

    h_rm_first = tmp_path / "ledger-rm-first"
    (h_rm_first / ".cursor" / "hooks").mkdir(parents=True)
    (h_rm_first / ".cursor" / "hooks" / "tortoise-session-end.sh").write_bytes(
        end_spec.source.read_bytes(),
    )
    custom_rm_first = tmp_path / "custom-rm-first"
    orig_rm_art = _cap_mod._remove_artifact
    rm_entered = threading.Event()
    rm_first_results: list[object] = []
    inst_after_results: list[object] = []

    def paused_rm_artifact(dst: Path, shipped: bytes | None, *, dry_run: bool, actions: list[str]) -> bool:
        if (
            not dry_run
            and dst == h_rm_first / ".cursor" / "hooks" / "tortoise-session-end.sh"
            and not rm_entered.is_set()
        ):
            rm_entered.set()
            time.sleep(0.25)
        return orig_rm_art(dst, shipped, dry_run=dry_run, actions=actions)

    def run_rm_first() -> None:
        rm_first_results.append(remove_capture("cursor", home=h_rm_first, include_inject=True))

    def run_inst_second() -> None:
        assert rm_entered.wait(timeout=5)
        inst_after_results.append(install_capture("cursor", home=h_rm_first))

    monkeypatch.setenv("HOME", str(h_rm_first))
    monkeypatch.setenv("GROK_HOME", str(custom_rm_first))
    with monkeypatch.context() as mp:
        mp.setattr(_cap_mod, "_remove_artifact", paused_rm_artifact)
        t_rm = threading.Thread(target=run_rm_first)
        t_in = threading.Thread(target=run_inst_second)
        t_rm.start()
        t_in.start()
        t_rm.join(timeout=10)
        t_in.join(timeout=10)
    assert len(rm_first_results) == 1 and rm_first_results[0].ok, rm_first_results
    assert len(inst_after_results) == 1 and inst_after_results[0].ok, inst_after_results
    assert (h_rm_first / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
    assert (custom_rm_first / "hooks" / "tortoise.json").is_file()
    assert (h_rm_first / hook_install.COMPANION_ROOTS_RELPATH).is_file()
    assert hook_install.detect_install(h_rm_first / ".cursor", "cursor", home=h_rm_first) == []

    # 4. P2 concurrent ledger updates (in-process thread AND separate process)
    #    never lose a root, prune respects only_prune, and symlinked lockfile
    #    is refused pre-write.
    h_conc = tmp_path / "ledger-conc"
    h_conc.mkdir()
    root_a = tmp_path / "custom-a"
    root_b = tmp_path / "custom-b"
    root_c = tmp_path / "custom-c"
    default_conc = h_conc / ".grok"
    orig_atomic = hook_install._atomic_write_text
    a_in_write = threading.Event()
    c_ready = tmp_path / "proc-c-ready"
    errors: list[object] = []

    def slow_atomic(path: Path, text: str, mode: int | None = None) -> None:
        if path.name == "grok-companion-roots.json" and str(root_a) in text and not a_in_write.is_set():
            a_in_write.set()
            deadline = time.monotonic() + 5.0
            while not c_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.25)
        orig_atomic(path, text, mode=mode)

    def run_rec(custom: Path, wait_first: bool) -> None:
        if wait_first:
            assert a_in_write.wait(timeout=5)
        wrote, err = hook_install._record_companion_root(h_conc, custom, default_conc)
        errors.append((custom, wrote, err))

    proc_c: list[subprocess.CompletedProcess[str]] = []

    def run_proc_c() -> None:
        assert a_in_write.wait(timeout=5)
        proc_c.append(subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from pathlib import Path; "
                    "from tortoise import hook_install; "
                    "Path(sys.argv[4]).write_text('ready', encoding='utf-8'); "
                    "w, e = hook_install._record_companion_root("
                    "Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])); "
                    "assert w and e is None, (w, e)"
                ),
                str(h_conc),
                str(root_c),
                str(default_conc),
                str(c_ready),
            ],
            capture_output=True, text=True, timeout=10,
        ))

    with monkeypatch.context() as mp:
        mp.setattr(hook_install, "_atomic_write_text", slow_atomic)
        t_a = threading.Thread(target=run_rec, args=(root_a, False))
        t_b = threading.Thread(target=run_rec, args=(root_b, True))
        t_c = threading.Thread(target=run_proc_c)
        t_a.start()
        t_b.start()
        t_c.start()
        t_a.join(timeout=10)
        t_b.join(timeout=10)
        t_c.join(timeout=10)
    assert all(err is None and wrote for _c, wrote, err in errors), errors
    assert len(proc_c) == 1 and proc_c[0].returncode == 0, proc_c
    ledger_conc = h_conc / hook_install.COMPANION_ROOTS_RELPATH
    recorded_conc = json.loads(ledger_conc.read_text(encoding="utf-8"))["roots"]
    assert {str(root_a), str(root_b), str(root_c)}.issubset(set(recorded_conc)), recorded_conc
    hook_install._prune_recorded_companion_roots(
        h_conc, layout.companion, only_prune=frozenset({str(root_a), str(root_c)}),
    )
    assert ledger_conc.is_file(), "prune dropped a root outside only_prune and unlinked ledger"
    assert json.loads(ledger_conc.read_text(encoding="utf-8"))["roots"] == [str(root_b)]

    h_lock_sym = tmp_path / "ledger-lock-symlink"
    (h_lock_sym / ".tortoise").mkdir(parents=True)
    lock_target = tmp_path / "outside-lock"
    lock_target.write_text("", encoding="utf-8")
    (h_lock_sym / hook_install.COMPANION_ROOTS_LOCK_RELPATH).symlink_to(lock_target)
    monkeypatch.setenv("HOME", str(h_lock_sym))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-lock-sym"))
    assert not install_capture("cursor", home=h_lock_sym, dry_run=True).ok
    assert not install_capture("cursor", home=h_lock_sym).ok

    # 5. P2 embedded NUL byte in ledger entry refuses cleanly everywhere.
    h_nul = tmp_path / "ledger-nul"
    (h_nul / ".tortoise").mkdir(parents=True)
    (h_nul / hook_install.COMPANION_ROOTS_RELPATH).write_text(
        json.dumps({"roots": ["/bad\u0000root"]}), encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(h_nul))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-nul"))
    nul_inst = install_capture("cursor", home=h_nul)
    nul_up = hook_install.upgrade_install(h_nul / ".cursor", "cursor", home=h_nul)
    nul_rm = remove_capture("cursor", home=h_nul)
    nul_findings = hook_install.detect_install(h_nul / ".cursor", "cursor", home=h_nul)
    assert any(
        f.blocking and "invalid companion root entry" in f.detail
        for f in nul_findings
    ), nul_findings
    assert not nul_inst.ok and "invalid companion root entry" in (nul_inst.error or "")
    assert nul_up.refused is not None and "invalid companion root entry" in nul_up.refused
    assert not nul_rm.ok and "invalid companion root entry" in (nul_rm.error or "")

    # 6. P2 overlapping GROK_HOME paths refuse pre-write with zero dirs created.
    for ov_label, ov_rel in (
        ("hooks-json", ".cursor/hooks.json"),
        ("end-script", ".cursor/hooks/tortoise-session-end.sh"),
        ("tortoise-settings", ".tortoise/settings.json"),
        ("hook-src-dir", ".tortoise/hook-src-dir"),
    ):
        h_ov = tmp_path / f"ov-{ov_label}"
        h_ov.mkdir()
        monkeypatch.setenv("HOME", str(h_ov))
        monkeypatch.setenv("GROK_HOME", str(h_ov / ov_rel))
        dry_ov = install_capture("cursor", home=h_ov, dry_run=True)
        real_ov = install_capture("cursor", home=h_ov)
        up_ov = hook_install.upgrade_install(h_ov / ".cursor", "cursor", home=h_ov)
        rm_ov = remove_capture("cursor", home=h_ov)
        ov_findings = hook_install.detect_install(h_ov / ".cursor", "cursor", home=h_ov)
        assert not dry_ov.ok and "overlaps" in (dry_ov.error or ""), (ov_label, dry_ov)
        assert not real_ov.ok and "overlaps" in (real_ov.error or ""), (ov_label, real_ov)
        assert up_ov.refused is not None and "overlaps" in up_ov.refused, (ov_label, up_ov)
        assert not rm_ov.ok and "overlaps" in (rm_ov.error or ""), (ov_label, rm_ov)
        assert any(f.blocking for f in ov_findings), (ov_label, ov_findings)
        assert not (h_ov / ov_rel).exists(), ov_label

    # 6b. Symlinked $GROK_HOME overlapping a primary file is refused too.
    h_ovs = tmp_path / "ov-symlinked"
    (h_ovs / ".cursor").mkdir(parents=True)
    grok_link = h_ovs / "link-to-hooks-json"
    grok_link.symlink_to(h_ovs / ".cursor" / "hooks.json")
    monkeypatch.setenv("HOME", str(h_ovs))
    monkeypatch.setenv("GROK_HOME", str(grok_link))
    sym_ov = install_capture("cursor", home=h_ovs, dry_run=True)
    assert not sym_ov.ok and "overlaps" in (sym_ov.error or ""), sym_ov
    assert not (h_ovs / ".cursor" / "hooks.json").exists()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 6c. Fresh home under a symlinked ancestor: the ledger lock key must be
    # stable before/after mkdir (a lexical/resolved mismatch self-deadlocks).
    h_sym_real = tmp_path / "sym-real"
    h_sym_real.mkdir()
    h_sym_link = tmp_path / "sym-link"
    h_sym_link.symlink_to(h_sym_real)
    h_sym = h_sym_link / "fresh-home"
    monkeypatch.setenv("HOME", str(h_sym))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-sym-home"))
    sym_results: list[object] = []
    t_sym = threading.Thread(
        target=lambda: sym_results.append(install_capture("cursor", home=h_sym)))
    t_sym.start()
    t_sym.join(timeout=10)
    assert not t_sym.is_alive(), "ledger lock self-deadlock on symlinked fresh home"
    assert len(sym_results) == 1 and sym_results[0].ok, sym_results
    assert (h_sym_real / "fresh-home" / ".tortoise" / "grok-companion-roots.json").is_file()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # 6d. No-op remove on a never-installed or nonexistent home writes nothing.
    h_noop = tmp_path / "noop-home"
    h_noop.mkdir()
    monkeypatch.setenv("HOME", str(h_noop))
    monkeypatch.delenv("GROK_HOME", raising=False)
    noop_res = remove_capture("cursor", home=h_noop)
    assert noop_res.ok and not noop_res.changed, noop_res
    assert not (h_noop / ".tortoise").exists()
    h_missing = tmp_path / "missing-home"
    noop_res2 = remove_capture("cursor", home=h_missing)
    assert noop_res2.ok and not noop_res2.changed, noop_res2
    assert not h_missing.exists()

    # Round-3 #8 (P3): no-op removal with unrelated or empty .cursor/hooks.json
    # writes nothing; corrupt .cursor/hooks.json refuses without creating .tortoise.
    for unrel_label, unrel_body in (
        ("empty", "{}"),
        ("foreign", json.dumps({
            "version": 1,
            "hooks": {"stop": [{"command": "/usr/local/bin/unrelated"}]},
        })),
    ):
        h_unrel = tmp_path / f"noop-unrel-{unrel_label}"
        (h_unrel / ".cursor").mkdir(parents=True)
        (h_unrel / ".cursor" / "hooks.json").write_text(unrel_body, encoding="utf-8")
        monkeypatch.setenv("HOME", str(h_unrel))
        monkeypatch.delenv("GROK_HOME", raising=False)
        for inc in (False, True):
            ur = remove_capture("cursor", home=h_unrel, include_inject=inc)
            assert ur.ok and not ur.changed, (unrel_label, inc, ur)
            assert not (h_unrel / ".tortoise").exists(), (unrel_label, inc)
    h_corrupt = tmp_path / "noop-corrupt"
    (h_corrupt / ".cursor").mkdir(parents=True)
    (h_corrupt / ".cursor" / "hooks.json").write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("HOME", str(h_corrupt))
    cor_res = remove_capture("cursor", home=h_corrupt)
    assert not cor_res.ok, cor_res
    assert not (h_corrupt / ".tortoise").exists()

    # Round-3 #7 (P2): install_capture holds the companion transaction lock
    # across record_hook_src_dir_for_install.
    if os.name != "nt":
        h_lock_src = tmp_path / "install-holds-lock-src-dir"
        h_lock_src.mkdir()
        monkeypatch.setenv("HOME", str(h_lock_src))
        monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-lock-src"))
        orig_rec_src = hook_install.record_hook_src_dir_for_install
        lock_src_calls: list[bool] = []

        def checked_rec_src(h_name: str, *, root: Path, home: Path | None = None) -> bool:
            lock_p = h_lock_src / hook_install.COMPANION_ROOTS_LOCK_RELPATH
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys\n"
                        "fd = open(sys.argv[1], 'r+')\n"
                        "try:\n"
                        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                        "except BlockingIOError:\n"
                        "    sys.exit(0)\n"
                        "sys.exit(1)\n"
                    ),
                    str(lock_p),
                ],
                capture_output=True, text=True, timeout=10,
            )
            assert probe.returncode == 0, (
                f"companion lock not held during record_hook_src_dir_for_install: "
                f"rc={probe.returncode} err={probe.stderr}"
            )
            lock_src_calls.append(True)
            return orig_rec_src(h_name, root=root, home=home)

        with monkeypatch.context() as mp:
            mp.setattr(hook_install, "record_hook_src_dir_for_install", checked_rec_src)
            assert install_capture("cursor", home=h_lock_src).ok
        assert lock_src_calls == [True]
        assert (h_lock_src / ".tortoise" / "hook-src-dir").is_file()
        monkeypatch.delenv("GROK_HOME", raising=False)

    # 7. P2 ledger-only repair reports changed=True and actions, then stays idempotent.
    h_led = tmp_path / "ledger-repair"
    h_led.mkdir()
    custom_led = tmp_path / "custom-led"
    monkeypatch.setenv("HOME", str(h_led))
    monkeypatch.setenv("GROK_HOME", str(custom_led))
    assert install_capture("cursor", home=h_led).ok
    ledger_led = h_led / hook_install.COMPANION_ROOTS_RELPATH
    ledger_led.unlink()
    dry_inst_led = install_capture("cursor", home=h_led, dry_run=True)
    assert dry_inst_led.ok and dry_inst_led.changed is True, dry_inst_led
    assert any("would record" in a for a in dry_inst_led.actions), dry_inst_led.actions
    assert not ledger_led.exists()
    real_inst_led = install_capture("cursor", home=h_led)
    assert real_inst_led.ok and real_inst_led.changed is True, real_inst_led
    assert any("recorded" in a for a in real_inst_led.actions), real_inst_led.actions
    assert ledger_led.is_file()
    idem_inst_led = install_capture("cursor", home=h_led)
    assert idem_inst_led.ok and idem_inst_led.changed is False, idem_inst_led

    ledger_led.unlink()
    # Round-4 #5 (P2): missing or empty custom-root ledger surfaces a repairable
    # blocking finding in detect_install (not manual-fix).
    for miss_label, miss_body in (("deleted", None), ("empty-roots", '{"roots": []}\n')):
        if miss_body is None:
            ledger_led.unlink(missing_ok=True)
        else:
            ledger_led.write_text(miss_body, encoding="utf-8")
        miss_findings = hook_install.detect_install(h_led / ".cursor", "cursor", home=h_led)
        assert any(
            f.kind == "missing-companion-root-record"
            and f.blocking
            and not hook_install.is_manual_fix(f.kind)
            for f in miss_findings
        ), (miss_label, miss_findings)
    ledger_led.unlink()
    dry_up_led = hook_install.upgrade_install(h_led / ".cursor", "cursor", dry_run=True, home=h_led)
    assert dry_up_led.ok and dry_up_led.changed is True, dry_up_led
    assert any("would record" in a for a in dry_up_led.actions), dry_up_led.actions
    assert not ledger_led.exists()
    real_up_led = hook_install.upgrade_install(h_led / ".cursor", "cursor", home=h_led)
    assert real_up_led.ok and real_up_led.changed is True, real_up_led
    assert any("recorded" in a for a in real_up_led.actions), real_up_led.actions
    assert real_up_led.findings_after == [], real_up_led.findings_after
    assert ledger_led.is_file()
    idem_up_led = hook_install.upgrade_install(h_led / ".cursor", "cursor", home=h_led)
    assert idem_up_led.ok and idem_up_led.changed is False, idem_up_led

    # Remove reports ledger-only prune changes and previews them under dry-run.
    h_rpr = tmp_path / "ledger-remove-prune"
    h_rpr.mkdir()
    custom_rpr = tmp_path / "custom-remove-prune"
    monkeypatch.setenv("HOME", str(h_rpr))
    monkeypatch.setenv("GROK_HOME", str(custom_rpr))
    assert install_capture("cursor", home=h_rpr).ok
    ledger_rpr = h_rpr / hook_install.COMPANION_ROOTS_RELPATH
    assert ledger_rpr.is_file()
    shutil.rmtree(h_rpr / ".cursor", ignore_errors=True)
    comp_rpr = layout.companion.registration_path(custom_rpr)
    shutil.rmtree(comp_rpr.parent, ignore_errors=True)
    dry_rm_rpr = remove_capture("cursor", home=h_rpr, dry_run=True, include_inject=True)
    assert dry_rm_rpr.ok and dry_rm_rpr.changed is True, dry_rm_rpr
    assert any("would prune" in a for a in dry_rm_rpr.actions), dry_rm_rpr.actions
    assert ledger_rpr.is_file()
    lock_rpr = h_rpr / hook_install.COMPANION_ROOTS_LOCK_RELPATH
    lock_rpr.unlink(missing_ok=True)
    dry_rm_rpr_lock = remove_capture("cursor", home=h_rpr, dry_run=True, include_inject=True)
    assert dry_rm_rpr_lock.ok and dry_rm_rpr_lock.changed is True, dry_rm_rpr_lock
    assert not lock_rpr.exists(), "dry-run must not create the ledger lockfile"
    real_rm_rpr = remove_capture("cursor", home=h_rpr, include_inject=True)
    assert real_rm_rpr.ok and real_rm_rpr.changed is True, real_rm_rpr
    assert any("pruned" in a for a in real_rm_rpr.actions), real_rm_rpr.actions
    assert not ledger_rpr.exists()
    idem_rm_rpr = remove_capture("cursor", home=h_rpr, include_inject=True)
    assert idem_rm_rpr.ok and idem_rm_rpr.changed is False, idem_rm_rpr
    monkeypatch.delenv("GROK_HOME", raising=False)

    h_wrm = tmp_path / "wrong-case-remove-preview"
    h_wrm.mkdir()
    monkeypatch.setenv("HOME", str(h_wrm))
    assert install_capture("cursor", home=h_wrm).ok
    gp_wrm = h_wrm / ".grok" / "hooks" / "tortoise.json"
    gp_wrm.rename(gp_wrm.parent / "Tortoise.json")
    dry_wrm = remove_capture("cursor", home=h_wrm, dry_run=True, include_inject=True)
    assert dry_wrm.ok and dry_wrm.changed is True, dry_wrm
    assert any(
        ("would remove" in a and "Tortoise.json" in a)
        or (
            "would rename" in a
            and "Tortoise.json" in a
            and "tortoise.json" in a
        )
        for a in dry_wrm.actions
    ), dry_wrm.actions
    assert "tortoise.json" not in os.listdir(gp_wrm.parent) and "Tortoise.json" in os.listdir(gp_wrm.parent)

    h_ref = tmp_path / "refused-no-state-dir"
    h_ref.mkdir()
    monkeypatch.setenv("HOME", str(h_ref))
    monkeypatch.delenv("GROK_HOME", raising=False)
    (h_ref / ".cursor").mkdir()
    (h_ref / ".cursor" / "hooks.json").write_text("{not-json", encoding="utf-8")
    assert not install_capture("cursor", home=h_ref).ok
    assert not (h_ref / ".tortoise").exists(), "refused install must not write state dir"
    assert hook_install.upgrade_install(
        h_ref / ".cursor", "cursor", home=h_ref).refused is not None
    assert not (h_ref / ".tortoise").exists(), "refused upgrade must not write state dir"
    (h_ref / ".cursor" / "hooks").mkdir()
    (h_ref / ".cursor" / "hooks" / "tortoise-session-end.sh").write_text(
        "#!/bin/sh\n", encoding="utf-8")
    assert not remove_capture("cursor", home=h_ref, include_inject=True).ok
    assert not (h_ref / ".tortoise").exists(), "refused remove must not write state dir"

    # Refusals from companion state (hardlink alias) leave ~/.tortoise absent too.
    h_ref_hl = tmp_path / "refused-no-state-dir-hardlink"
    h_ref_hl.mkdir()
    monkeypatch.setenv("HOME", str(h_ref_hl))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_ref_hl).ok
    gp_ref_hl = h_ref_hl / ".grok" / "hooks" / "tortoise.json"
    os.link(gp_ref_hl, gp_ref_hl.parent / "backup.json")
    shutil.rmtree(h_ref_hl / ".tortoise")
    assert not install_capture("cursor", home=h_ref_hl).ok
    assert not (h_ref_hl / ".tortoise").exists(), (
        "hardlink-alias install refusal must not write state dir")
    assert hook_install.upgrade_install(
        h_ref_hl / ".cursor", "cursor", home=h_ref_hl).refused is not None
    assert not (h_ref_hl / ".tortoise").exists(), (
        "hardlink-alias upgrade refusal must not write state dir")
    assert not remove_capture("cursor", home=h_ref_hl, include_inject=True).ok
    assert not (h_ref_hl / ".tortoise").exists(), (
        "hardlink-alias remove refusal must not write state dir")
    h_ref_wc = tmp_path / "refused-wrong-case"
    h_ref_wc.mkdir()
    monkeypatch.setenv("HOME", str(h_ref_wc))
    wc_dir = h_ref_wc / ".grok" / "hooks"
    wc_dir.mkdir(parents=True)
    (wc_dir / "TORTOISE.JSON").write_text(json.dumps({
        "hooks": {
            "Stop": [{"hooks": [{
                "type": "command", "command": "/bin/foreign-stop",
            }]}],
        },
    }), encoding="utf-8")
    assert not install_capture("cursor", home=h_ref_wc).ok
    assert not (h_ref_wc / ".tortoise").exists(), "refused install must not write state dir"
    assert hook_install.upgrade_install(
        h_ref_wc / ".cursor", "cursor", home=h_ref_wc).refused is not None
    assert not (h_ref_wc / ".tortoise").exists(), "refused upgrade must not write state dir"

    # Round-4 #4 (P2): hard-link aliases registered via Grok's hooks-paths
    # (directory target, direct file target, or unreadable hooks-paths) refuse
    # across detect, install, upgrade, and remove.
    h_hp = tmp_path / "hooks-paths-alias"
    h_hp.mkdir()
    monkeypatch.setenv("HOME", str(h_hp))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_hp).ok
    r_hp = h_hp / ".cursor"
    gp_hp = h_hp / ".grok" / "hooks" / "tortoise.json"
    extras_hp = h_hp / "extras"
    extras_hp.mkdir()
    hp_alias = extras_hp / "alias.json"
    os.link(gp_hp, hp_alias)
    hp_file = h_hp / ".grok" / "hooks-paths"
    hp_file.write_text(f"{extras_hp}\n", encoding="utf-8")
    hp_findings = hook_install.detect_install(r_hp, "cursor", home=h_hp)
    assert any(
        f.kind == "settings-unreadable-entry" and "alias.json" in f.detail and f.blocking
        for f in hp_findings
    ), hp_findings
    assert not any(f.kind == "settings-hardlinked" for f in hp_findings), hp_findings
    assert not install_capture("cursor", home=h_hp).ok
    assert hook_install.upgrade_install(r_hp, "cursor", home=h_hp).refused is not None
    assert not remove_capture("cursor", home=h_hp, include_inject=True).ok
    assert (r_hp / "hooks" / "tortoise-session-end.sh").is_file()
    hp_alias.unlink()
    direct_hp = extras_hp / "direct-alias.cfg"
    os.link(gp_hp, direct_hp)
    hp_file.write_text(f"{direct_hp}\n", encoding="utf-8")
    hp_direct_findings = hook_install.detect_install(r_hp, "cursor", home=h_hp)
    assert any(
        f.kind == "settings-unreadable-entry" and "direct-alias.cfg" in f.detail and f.blocking
        for f in hp_direct_findings
    ), hp_direct_findings
    assert not install_capture("cursor", home=h_hp).ok
    assert hook_install.upgrade_install(r_hp, "cursor", home=h_hp).refused is not None
    assert not remove_capture("cursor", home=h_hp, include_inject=True).ok
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        hp_file.chmod(0o000)
        try:
            hp_unr_findings = hook_install.detect_install(r_hp, "cursor", home=h_hp)
            assert any(
                f.kind == "settings-unreadable-entry" and "unreadable" in f.detail and f.blocking
                for f in hp_unr_findings
            ), hp_unr_findings
            assert not install_capture("cursor", home=h_hp).ok
            assert hook_install.upgrade_install(r_hp, "cursor", home=h_hp).refused is not None
            assert not remove_capture("cursor", home=h_hp, include_inject=True).ok
        finally:
            hp_file.chmod(0o644)
    direct_hp.unlink()
    hp_file.unlink()

    # Round-4 #6 (P2): default-root install refuses a corrupt ledger pre-write.
    h_def_bad = tmp_path / "default-corrupt-ledger"
    (h_def_bad / ".tortoise").mkdir(parents=True)
    (h_def_bad / hook_install.COMPANION_ROOTS_RELPATH).write_text("{", encoding="utf-8")
    monkeypatch.setenv("HOME", str(h_def_bad))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert not install_capture("cursor", home=h_def_bad, dry_run=True).ok
    assert not install_capture("cursor", home=h_def_bad).ok
    assert not (h_def_bad / ".cursor").exists()
    assert not (h_def_bad / ".grok").exists()

    # Round-4 #7 (P3): case-insensitive symlink dedup removes wrong-case file
    # cleanly when ~/.grok symlinks to the active custom GROK_HOME.
    h_cidedup = tmp_path / "ci-symlink-dedup"
    h_cidedup.mkdir()
    custom_cidedup = tmp_path / "custom-cidedup"
    monkeypatch.setenv("HOME", str(h_cidedup))
    monkeypatch.setenv("GROK_HOME", str(custom_cidedup))
    assert install_capture("cursor", home=h_cidedup).ok
    (h_cidedup / ".grok").symlink_to(custom_cidedup)
    gp_cidedup = custom_cidedup / "hooks" / "tortoise.json"
    gp_cidedup_wc = custom_cidedup / "hooks" / "Tortoise.json"
    gp_cidedup.rename(gp_cidedup_wc)
    cidedup_rm = remove_capture("cursor", home=h_cidedup, include_inject=True)
    assert cidedup_rm.ok, cidedup_rm
    assert not gp_cidedup_wc.exists()
    assert not (h_cidedup / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()

    # Round-4 #8 (P3): unrelated globs inside hooks dir stay foreign across all ops.
    h_ug = tmp_path / "unrelated-glob"
    h_ug.mkdir()
    monkeypatch.setenv("HOME", str(h_ug))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_ug).ok
    r_ug = h_ug / ".cursor"
    audit_ug = r_ug / "hooks" / "audit-ok.sh"
    audit_ug.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    audit_ug.chmod(0o755)
    gp_ug = h_ug / ".grok" / "hooks" / "tortoise.json"
    ug_doc = json.loads(gp_ug.read_text(encoding="utf-8"))
    ug_doc["hooks"]["Stop"] = [{
        "hooks": [{"type": "command", "command": "exec ~/.cursor/hooks/audit-*.sh"}],
    }]
    gp_ug.write_text(json.dumps(ug_doc), encoding="utf-8")
    assert hook_install._classify_companion_handler_command(
        "exec ~/.cursor/hooks/audit-*.sh",
        hook_install._companion_spec_command(layout, end_spec, r_ug),
        end_spec,
        layout,
        r_ug,
        source_dir=h_ug / ".grok" / "hooks",
    ) == "foreign"
    assert hook_install._classify_companion_handler_command(
        "exec /opt/other/hoo?s/tortoise-session-end.sh",
        hook_install._companion_spec_command(layout, end_spec, r_ug),
        end_spec,
        layout,
        r_ug,
        source_dir=h_ug / ".grok" / "hooks",
    ) == "foreign"
    assert hook_install.detect_install(r_ug, "cursor", home=h_ug) == []
    assert hook_install.upgrade_install(r_ug, "cursor", home=h_ug).ok
    assert remove_capture("cursor", home=h_ug, include_inject=True).ok
    assert "Stop" in json.loads(gp_ug.read_text(encoding="utf-8"))["hooks"]

    # Round-5 #1 (P2): symlinked registry file & dir-entry pointing to a
    # backing hard-link of tortoise.json must refuse across all 4 ops.
    h_sr = tmp_path / "r5-symlink-registry"
    h_sr.mkdir()
    monkeypatch.setenv("HOME", str(h_sr))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_sr).ok
    r_sr = h_sr / ".cursor"
    gp_sr = h_sr / ".grok" / "hooks" / "tortoise.json"
    backing_sr = h_sr / "backing"
    os.link(gp_sr, backing_sr)
    sym_file_sr = h_sr / "alias.cfg"
    sym_file_sr.symlink_to(backing_sr)
    hp_sr = h_sr / ".grok" / "hooks-paths"
    hp_sr.write_text(f"{sym_file_sr}\n", encoding="utf-8")
    sr_findings = hook_install.detect_install(r_sr, "cursor", home=h_sr)
    assert any(
        f.kind == "settings-unreadable-entry" and "alias.cfg" in f.detail and f.blocking
        for f in sr_findings
    ), sr_findings
    assert not any(f.kind == "settings-hardlinked" for f in sr_findings), sr_findings
    assert not install_capture("cursor", home=h_sr).ok
    assert hook_install.upgrade_install(r_sr, "cursor", home=h_sr).refused is not None
    assert not remove_capture("cursor", home=h_sr, include_inject=True).ok
    assert (r_sr / "hooks" / "tortoise-session-end.sh").is_file()
    extras_sr = h_sr / "extras"
    extras_sr.mkdir()
    sym_dir_ent_sr = extras_sr / "alias.json"
    sym_dir_ent_sr.symlink_to(backing_sr)
    hp_sr.write_text(f"{extras_sr}\n", encoding="utf-8")
    srd_findings = hook_install.detect_install(r_sr, "cursor", home=h_sr)
    assert any(
        f.kind == "settings-unreadable-entry" and "alias.json" in f.detail and f.blocking
        for f in srd_findings
    ), srd_findings
    assert not install_capture("cursor", home=h_sr).ok
    assert hook_install.upgrade_install(r_sr, "cursor", home=h_sr).refused is not None
    assert not remove_capture("cursor", home=h_sr, include_inject=True).ok

    # Round-5 #2 (P2): registry path crossing a symlink with `..` must not
    # lexically collapse onto `.grok/hooks`.
    h_rd = tmp_path / "r5-registry-dotdot"
    h_rd.mkdir()
    monkeypatch.setenv("HOME", str(h_rd))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_rd).ok
    r_rd = h_rd / ".cursor"
    gp_rd = h_rd / ".grok" / "hooks" / "tortoise.json"
    (h_rd / "other" / "child").mkdir(parents=True)
    (h_rd / "other" / "hooks").mkdir(parents=True)
    (h_rd / ".grok" / "via").symlink_to(h_rd / "other" / "child")
    os.link(gp_rd, h_rd / "other" / "hooks" / "alias.json")
    (h_rd / ".grok" / "hooks-paths").write_text(
        f"{h_rd / '.grok' / 'via' / '..' / 'hooks'}\n", encoding="utf-8",
    )
    rd_findings = hook_install.detect_install(r_rd, "cursor", home=h_rd)
    assert any(
        f.kind == "settings-unreadable-entry" and "alias.json" in f.detail and f.blocking
        for f in rd_findings
    ), rd_findings
    assert not install_capture("cursor", home=h_rd).ok
    assert hook_install.upgrade_install(r_rd, "cursor", home=h_rd).refused is not None
    assert not remove_capture("cursor", home=h_rd, include_inject=True).ok
    assert (r_rd / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-5 #3 (P2): ~user path with `..` crossing a symlink preserves the
    # symlink traversal through inode matching.
    if os.name != "nt":
        import pwd

        pw = pwd.getpwuid(os.getuid())
        h_tu = tmp_path / "r5-tilde-user-dotdot"
        h_tu.mkdir()
        monkeypatch.setenv("HOME", str(h_tu))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_tu).ok
        r_tu = h_tu / ".cursor"
        (r_tu / "hooks" / "child").mkdir(parents=True)
        (h_tu / "link").symlink_to(r_tu / "hooks" / "child")
        rel_tu = os.path.relpath(h_tu, pw.pw_dir)
        cmd_tu = f"exec ~{pw.pw_name}/{rel_tu}/link/../tortoise-session-end.sh"
        assert hook_install._classify_companion_handler_command(
            cmd_tu,
            hook_install._companion_spec_command(layout, end_spec, r_tu),
            end_spec,
            layout,
            r_tu,
            source_dir=h_tu / ".grok" / "hooks",
        ) == "ambiguous", cmd_tu
        gp_tu = h_tu / ".grok" / "hooks" / "tortoise.json"
        tu_doc = json.loads(gp_tu.read_text(encoding="utf-8"))
        tu_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": cmd_tu}]}]
        gp_tu.write_text(json.dumps(tu_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_tu, include_inject=True).ok
        assert (r_tu / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-5 #4 (P2): parent-dir globs crossing symlink aliases match our script.
    h_pgs = tmp_path / "r5-parent-glob-sym"
    h_pgs.mkdir()
    monkeypatch.setenv("HOME", str(h_pgs))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_pgs).ok
    r_pgs = h_pgs / ".cursor"
    (h_pgs / "alias").symlink_to(r_pgs)
    for pgs_cmd in (
        "exec ~/alias/hoo?s/tortoise-session-end.sh",
        "exec ~/ali*s/hoo?s/tortoise-session-end.sh",
    ):
        assert hook_install._classify_companion_handler_command(
            pgs_cmd,
            hook_install._companion_spec_command(layout, end_spec, r_pgs),
            end_spec,
            layout,
            r_pgs,
            source_dir=h_pgs / ".grok" / "hooks",
        ) == "ambiguous", pgs_cmd
        gp_pgs = h_pgs / ".grok" / "hooks" / "tortoise.json"
        pgs_doc = json.loads(gp_pgs.read_text(encoding="utf-8"))
        pgs_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": pgs_cmd}]}]
        gp_pgs.write_text(json.dumps(pgs_doc), encoding="utf-8")
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking
            for f in hook_install.detect_install(r_pgs, "cursor", home=h_pgs)
        ), pgs_cmd
        assert not install_capture("cursor", home=h_pgs).ok, pgs_cmd
        assert hook_install.upgrade_install(r_pgs, "cursor", home=h_pgs).refused is not None, pgs_cmd
        assert not remove_capture("cursor", home=h_pgs, include_inject=True).ok, pgs_cmd
        assert (r_pgs / "hooks" / "tortoise-session-end.sh").is_file()
    for pgs_dyn_cmd in (
        "exec ~/alias/hooks/$SCRIPT",
        "exec ~/alias/hooks/${SCRIPT}",
        "exec ~/alias/hooks/$(cat /tmp/name)",
        "exec ~/.cursor/hoo?s/$SCRIPT",
        "exec $DIR/tortoise-session-end.sh",
        'cd "$HOME/.cu""rsor/hooks"; ./$SCRIPT',
    ):
        assert hook_install._classify_companion_handler_command(
            pgs_dyn_cmd,
            hook_install._companion_spec_command(layout, end_spec, r_pgs),
            end_spec,
            layout,
            r_pgs,
            source_dir=h_pgs / ".grok" / "hooks",
        ) == "ambiguous", pgs_dyn_cmd

    # Round-5 #5 (P2) & #6 (P2): bare brace-expanded commands and local `+=`
    # inheriting exported env vars match via process PATH; unrelated ranges stay foreign.
    h_bp = tmp_path / "r5-bare-brace-plus"
    h_bp.mkdir()
    monkeypatch.setenv("HOME", str(h_bp))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_bp).ok
    r_bp = h_bp / ".cursor"
    exp_bp = hook_install._companion_spec_command(layout, end_spec, r_bp)
    with monkeypatch.context() as mp:
        mp.setenv("PATH", f"{r_bp / 'hooks'}{os.pathsep}{os.environ.get('PATH', '')}")
        mp.setenv("S", "sess")
        for bp_cmd in (
            "exec tortoise-session-{end,other}.sh",
            "exec tortoise-session-{e..g}nd.sh",
            "S+=ionX; exec tortoise-${S%X}-end.sh",
            'A=tortoise-sessX; B=ion-end.shX; exec "${A%X}${B%X}"',
        ):
            assert hook_install._classify_companion_handler_command(
                bp_cmd,
                exp_bp,
                end_spec,
                layout,
                r_bp,
                source_dir=h_bp / ".grok" / "hooks",
            ) == "ambiguous", bp_cmd
        for bp_foreign in (
            "exec audit-{1..3}.sh",
            'echo "$HOME"',
            'echo "${HOME}"',
            'echo "$(date)"',
        ):
            assert hook_install._classify_companion_handler_command(
                bp_foreign,
                exp_bp,
                end_spec,
                layout,
                r_bp,
                source_dir=h_bp / ".grok" / "hooks",
            ) == "foreign", bp_foreign

    # Round-5 #7 (P2): FIFO hooks-paths never hangs upgrade/remove when
    # st_nlink == 1, and fails closed immediately when st_nlink > 1.
    if hasattr(os, "mkfifo"):
        h_fifo = tmp_path / "r5-fifo-registry"
        h_fifo.mkdir()
        monkeypatch.setenv("HOME", str(h_fifo))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_fifo).ok
        r_fifo = h_fifo / ".cursor"
        gp_fifo = h_fifo / ".grok" / "hooks" / "tortoise.json"
        hp_fifo = h_fifo / ".grok" / "hooks-paths"
        os.mkfifo(hp_fifo)
        assert hook_install.detect_install(r_fifo, "cursor", home=h_fifo) == []
        assert install_capture("cursor", home=h_fifo).ok
        fifo_up = hook_install.upgrade_install(r_fifo, "cursor", home=h_fifo)
        assert fifo_up.ok, fifo_up
        fifo_ext = h_fifo / "ext-hardlink"
        os.link(gp_fifo, fifo_ext)
        fifo_hl_findings = hook_install.detect_install(r_fifo, "cursor", home=h_fifo)
        assert any(
            f.kind == "settings-unreadable-entry" and "not a regular file" in f.detail
            for f in fifo_hl_findings
        ), fifo_hl_findings
        assert not install_capture("cursor", home=h_fifo).ok
        assert hook_install.upgrade_install(r_fifo, "cursor", home=h_fifo).refused is not None
        assert not remove_capture("cursor", home=h_fifo, include_inject=True).ok
        fifo_ext.unlink()
        fifo_rm = remove_capture("cursor", home=h_fifo, include_inject=True)
        assert fifo_rm.ok, fifo_rm

    # Round-5 #8 (P3): unrelated ranges and POSIX character classes stay foreign
    # while matching character classes stay ambiguous.
    h_rc = tmp_path / "r5-unrelated-range-class"
    h_rc.mkdir()
    monkeypatch.setenv("HOME", str(h_rc))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_rc).ok
    r_rc = h_rc / ".cursor"
    audit1 = r_rc / "hooks" / "audit-1.sh"
    audit1.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    audit1.chmod(0o755)
    exp_rc = hook_install._companion_spec_command(layout, end_spec, r_rc)
    for rc_foreign in (
        "exec ~/.cursor/hooks/audit-[[:digit:]].sh",
        "exec /opt/foreign/audit-{1..3}.sh",
        'notify-send "tortoise $(date)"',
        'echo "$(date) tortoise"',
    ):
        assert hook_install._classify_companion_handler_command(
            rc_foreign, exp_rc, end_spec, layout, r_rc,
            source_dir=h_rc / ".grok" / "hooks",
        ) == "foreign", rc_foreign
    assert hook_install._classify_companion_handler_command(
        "exec ~/.cursor/hooks/tortoise-session-en[[:alpha:]].sh",
        exp_rc, end_spec, layout, r_rc,
        source_dir=h_rc / ".grok" / "hooks",
    ) == "ambiguous"
    gp_rc = h_rc / ".grok" / "hooks" / "tortoise.json"
    rc_doc = json.loads(gp_rc.read_text(encoding="utf-8"))
    rc_doc["hooks"]["Stop"] = [
        {"hooks": [{"type": "command", "command": "exec ~/.cursor/hooks/audit-[[:digit:]].sh"}]},
        {"hooks": [{"type": "command", "command": "exec /opt/foreign/audit-{1..3}.sh"}]},
    ]
    gp_rc.write_text(json.dumps(rc_doc), encoding="utf-8")
    assert hook_install.detect_install(r_rc, "cursor", home=h_rc) == []
    assert hook_install.upgrade_install(r_rc, "cursor", home=h_rc).ok
    assert remove_capture("cursor", home=h_rc, include_inject=True).ok
    assert "Stop" in json.loads(gp_rc.read_text(encoding="utf-8"))["hooks"]

    # Round-5 #9 (P2): escaped lone surrogate in ledger refuses cleanly
    # (never raises UnicodeEncodeError) on both default and custom GROK_HOME.
    h_sur = tmp_path / "r5-ledger-surrogate"
    (h_sur / ".tortoise").mkdir(parents=True)
    (h_sur / hook_install.COMPANION_ROOTS_RELPATH).write_text(
        '{"roots":["/bad\\ud800"]}', encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(h_sur))
    monkeypatch.delenv("GROK_HOME", raising=False)
    sur_findings = hook_install.detect_install(h_sur / ".cursor", "cursor", home=h_sur)
    assert any(
        f.blocking and "invalid companion root entry" in f.detail for f in sur_findings
    ), sur_findings
    assert not install_capture("cursor", home=h_sur).ok
    assert hook_install.upgrade_install(h_sur / ".cursor", "cursor", home=h_sur).refused is not None
    assert not remove_capture("cursor", home=h_sur).ok
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom-sur"))
    assert hook_install.upgrade_install(h_sur / ".cursor", "cursor", home=h_sur).refused is not None
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-5 #9b (P2): a surrogateescape custom root round-trips through the
    # ledger, while a lone-surrogate root is refused on write (never poisons it).
    h_sur_ok = tmp_path / "r5-ledger-surrogateescape"
    h_sur_ok.mkdir()
    sur_dir = h_sur_ok / "grok\udcff"
    assert hook_install._is_valid_recorded_root_entry(str(sur_dir))
    sur_fs_ok = False
    try:
        sur_dir.mkdir()
        sur_dir.rmdir()
        sur_fs_ok = True
    except OSError:
        sur_fs_ok = False
    if sur_fs_ok:
        monkeypatch.setenv("HOME", str(h_sur_ok))
        monkeypatch.setenv("GROK_HOME", str(sur_dir))
        assert install_capture("cursor", home=h_sur_ok).ok
        assert hook_install.detect_install(h_sur_ok / ".cursor", "cursor", home=h_sur_ok) == []
        assert remove_capture("cursor", home=h_sur_ok, include_inject=True).ok
        monkeypatch.delenv("GROK_HOME", raising=False)
    h_lone = tmp_path / "r5-ledger-lone-write"
    h_lone.mkdir()
    monkeypatch.setenv("HOME", str(h_lone))
    bad_home = Path(str(h_lone) + "\ud800")
    assert not install_capture("cursor", home=bad_home).ok
    assert not (h_lone / hook_install.COMPANION_ROOTS_RELPATH).exists()
    assert hook_install.upgrade_install(bad_home / ".cursor", "cursor", home=bad_home).refused is not None

    # Round-6 #1 (P2): two distinct case-variant hard-link directory entries on
    # a case-sensitive FS must not trick _is_case_insensitive_fs into folding.
    h_ci_hl = tmp_path / "r6-ci-hardlink-dir"
    h_ci_hl.mkdir()
    orig_hl = h_ci_hl / "tortoise.json"
    orig_hl.write_text("{}", encoding="utf-8")
    fake_st = os.stat_result((0o100644, 999999, 42, 2, 0, 0, 2, 0, 0, 0))
    orig_lstat_fn = os.lstat
    orig_listdir_fn = os.listdir
    with monkeypatch.context() as mp:
        mp.setattr(
            os, "lstat",
            lambda p, *a, **kw: fake_st if Path(p).parent == h_ci_hl and Path(p).name in ("tortoise.json", "TORTOISE.JSON") else orig_lstat_fn(p, *a, **kw),
        )
        mp.setattr(
            os, "listdir",
            lambda p, *a, **kw: ["tortoise.json", "TORTOISE.JSON"] if Path(p) == h_ci_hl else orig_listdir_fn(p, *a, **kw),
        )
        assert hook_install._is_case_insensitive_fs(orig_hl) is False

    # Round-6 #2 (P2): POSIX character-class parent glob through a symlink.
    assert hook_install._classify_companion_handler_command(
        "exec ~/ali*s/hoo[[:alpha:]]s/tortoise-session-end.sh",
        hook_install._companion_spec_command(layout, end_spec, r_pgs),
        end_spec,
        layout,
        r_pgs,
        source_dir=h_pgs / ".grok" / "hooks",
    ) == "ambiguous"
    assert hook_install._classify_companion_handler_command(
        "exec ~/ali*s/aud[[:digit:]]t/audit.sh",
        hook_install._companion_spec_command(layout, end_spec, r_pgs),
        end_spec,
        layout,
        r_pgs,
        source_dir=h_pgs / ".grok" / "hooks",
    ) == "foreign"
    gp_pgs = h_pgs / ".grok" / "hooks" / "tortoise.json"
    pgs_doc = json.loads(gp_pgs.read_text(encoding="utf-8"))
    pgs_doc["hooks"]["Stop"] = [{
        "hooks": [{
            "type": "command",
            "command": "exec ~/ali*s/hoo[[:alpha:]]s/tortoise-session-end.sh",
        }],
    }]
    gp_pgs.write_text(json.dumps(pgs_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_pgs, include_inject=True).ok
    assert (r_pgs / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-6 #3 (P2): unresolvable brace range preserves case-folded and binding checks.
    assert hook_install._has_dynamic_shell_script_ref(
        'for p in .cursor/hooks/TORTOISE-SESSION-END.SH; do exec "$HOME/${p:-}"; done; : audit-{1..3}.sh',
        ['for p in .cursor/hooks/TORTOISE-SESSION-END.SH; do exec "$HOME/${p:-}"; done; : audit-{1..3}.sh'],
        {"HOME": str(h_pgs)},
        end_spec,
        {str(r_pgs / "hooks")},
        None,
        source_dir=h_pgs / ".grok" / "hooks",
        fs_case_insensitive=True,
    ) is True
    assert hook_install._classify_companion_handler_command(
        "cd ~/.cursor/hooks; ./script; : audit-{1..3}.sh",
        hook_install._companion_spec_command(layout, end_spec, r_pgs),
        end_spec,
        layout,
        r_pgs,
        source_dir=h_pgs / ".grok" / "hooks",
    ) == "ambiguous"
    assert hook_install._classify_companion_handler_command(
        "exec ~/.cursor/hooks/audit-{1..3}.sh",
        hook_install._companion_spec_command(layout, end_spec, r_pgs),
        end_spec,
        layout,
        r_pgs,
        source_dir=h_pgs / ".grok" / "hooks",
    ) == "foreign"

    # Round-6 #6 (P2): write-side root validation refuses lone surrogates before stat/fs.
    for fn_r6 in (
        hook_install._preflight_record_companion_root,
        hook_install._record_companion_root,
    ):
        ok_r6, err_r6 = fn_r6(h_lone, h_lone / "custom\ud800", h_lone / ".grok")
        assert ok_r6 is False and err_r6 is not None, (fn_r6, ok_r6, err_r6)

    # Round-6 #7 (P2): hooks-paths matches Rust str::lines() (preserves U+2028).
    h_u2028 = tmp_path / "r6-u2028-registry"
    h_u2028.mkdir()
    monkeypatch.setenv("HOME", str(h_u2028))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_u2028).ok
    r_u2028 = h_u2028 / ".cursor"
    gp_u2028 = h_u2028 / ".grok" / "hooks" / "tortoise.json"
    alias_u2028 = h_u2028 / "a\u2028b.cfg"
    os.link(gp_u2028, alias_u2028)
    (h_u2028 / ".grok" / "hooks-paths").write_text(f"{alias_u2028}\n", encoding="utf-8")
    u2028_findings = hook_install.detect_install(r_u2028, "cursor", home=h_u2028)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking and "\u2028" in f.detail
        for f in u2028_findings
    ), u2028_findings
    assert not install_capture("cursor", home=h_u2028).ok
    assert hook_install.upgrade_install(r_u2028, "cursor", home=h_u2028).refused is not None
    assert not remove_capture("cursor", home=h_u2028, include_inject=True).ok

    # Round-6 #8 (P3): partial substitutions with unrelated prefix stay foreign.
    for psub_foreign in (
        "exec ~/.cursor/hooks/audit-$(date).sh",
        "exec ~/.cursor/hooks/audit-${TAG}.sh",
    ):
        assert hook_install._classify_companion_handler_command(
            psub_foreign,
            hook_install._companion_spec_command(layout, end_spec, r_pgs),
            end_spec,
            layout,
            r_pgs,
            source_dir=h_pgs / ".grok" / "hooks",
        ) == "foreign", psub_foreign
    for psub_amb in (
        "exec ~/.cursor/hooks/$SCRIPT",
        "exec ~/.cursor/hooks/tortoise-$(echo session-end).sh",
    ):
        assert hook_install._classify_companion_handler_command(
            psub_amb,
            hook_install._companion_spec_command(layout, end_spec, r_pgs),
            end_spec,
            layout,
            r_pgs,
            source_dir=h_pgs / ".grok" / "hooks",
        ) == "ambiguous", psub_amb

    # Round-6 #9 (P3): dry-run removal previews ledger pruning when the custom
    # companion will become empty, and omits it when foreign handlers remain.
    h_dry_pr = tmp_path / "r6-dry-run-prune"
    h_dry_pr.mkdir()
    custom_dry_pr = tmp_path / "r6-custom-dry-prune"
    monkeypatch.setenv("HOME", str(h_dry_pr))
    monkeypatch.setenv("GROK_HOME", str(custom_dry_pr))
    assert install_capture("cursor", home=h_dry_pr).ok
    ledger_dry_pr = h_dry_pr / hook_install.COMPANION_ROOTS_RELPATH
    assert ledger_dry_pr.is_file()
    dry_pr = remove_capture("cursor", home=h_dry_pr, include_inject=True, dry_run=True)
    assert dry_pr.ok and any("would prune" in a for a in dry_pr.actions), dry_pr
    assert ledger_dry_pr.is_file()
    gp_dry_pr = layout.companion.registration_path(custom_dry_pr)
    dry_pr_doc = json.loads(gp_dry_pr.read_text(encoding="utf-8"))
    dry_pr_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "/bin/foreign-stop"}]}]
    gp_dry_pr.write_text(json.dumps(dry_pr_doc), encoding="utf-8")
    dry_pr_keep = remove_capture("cursor", home=h_dry_pr, include_inject=True, dry_run=True)
    assert dry_pr_keep.ok and not any("would prune" in a for a in dry_pr_keep.actions), dry_pr_keep
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-7: NUL byte in a wrong-case companion handler (known and unknown
    # events) is a refused finding, never a ValueError out of detect/upgrade.
    for ev_key in ("SessionEnd", "FutureCustomEvent"):
        h_nul = tmp_path / f"r7-companion-nul-{ev_key}"
        h_nul.mkdir()
        monkeypatch.setenv("HOME", str(h_nul))
        monkeypatch.delenv("GROK_HOME", raising=False)
        gp_nul_dir = h_nul / ".grok" / "hooks"
        gp_nul_dir.mkdir(parents=True)
        (gp_nul_dir / "TORTOISE.JSON").write_text(json.dumps({
            "hooks": {ev_key: [{"hooks": [{
                "type": "command",
                "command": "exec ~x\x00/tortoise-session-end.sh",
            }]}]},
        }), encoding="utf-8")
        nul_findings = hook_install.detect_install(h_nul / ".cursor", "cursor", home=h_nul)
        assert any(
            f.kind == "settings-unreadable-entry" and f.blocking for f in nul_findings
        ), (ev_key, nul_findings)
        assert hook_install.upgrade_install(
            h_nul / ".cursor", "cursor", home=h_nul).refused is not None, ev_key

    # Recorded companion roots are overlap-checked by detect/install/upgrade,
    # not only by remove.
    h_rec = tmp_path / "r8-recorded-overlap"
    h_rec.mkdir()
    monkeypatch.setenv("HOME", str(h_rec))
    monkeypatch.delenv("GROK_HOME", raising=False)
    ledger_rec = h_rec / hook_install.COMPANION_ROOTS_RELPATH
    ledger_rec.parent.mkdir(parents=True)
    ledger_rec.write_text(json.dumps({
        "roots": [str(h_rec / ".cursor" / "hooks.json")],
    }), encoding="utf-8")
    rec_findings = hook_install.detect_install(h_rec / ".cursor", "cursor", home=h_rec)
    assert any(
        f.blocking and "overlaps" in f.detail for f in rec_findings
    ), rec_findings
    assert not install_capture("cursor", home=h_rec).ok
    assert hook_install.upgrade_install(
        h_rec / ".cursor", "cursor", home=h_rec).refused is not None

    # Round-7 #1 (P2): backtick command substitution in script leaf stays ambiguous.
    h_r7 = tmp_path / "r7-shell"
    h_r7.mkdir()
    monkeypatch.setenv("HOME", str(h_r7))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r7).ok
    r_r7 = h_r7 / ".cursor"
    (h_r7 / "alias").symlink_to(r_r7)
    exp_r7 = hook_install._companion_spec_command(layout, end_spec, r_r7)
    for bt_amb in (
        "exec ~/.cursor/hooks/tortoise-`echo session-end`.sh",
        "exec ~/alias/hooks/tortoise-`echo session-end`.sh",
    ):
        assert hook_install._classify_companion_handler_command(
            bt_amb, exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
        ) == "ambiguous", bt_amb
        gp_r7 = h_r7 / ".grok" / "hooks" / "tortoise.json"
        r7_doc = json.loads(gp_r7.read_text(encoding="utf-8"))
        r7_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": bt_amb}]}]
        gp_r7.write_text(json.dumps(r7_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_r7, include_inject=True).ok, bt_amb
        assert (r_r7 / "hooks" / "tortoise-session-end.sh").is_file()
    for bt_for in ("exec ~/.cursor/hooks/audit-`date`.sh", "echo `date`"):
        assert hook_install._classify_companion_handler_command(
            bt_for, exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
        ) == "foreign", bt_for

    # Round-7 #2 (P2): find/xargs through a directory alias stays ambiguous.
    for fx_amb in (
        "find ~/alias/hooks -type f -perm -100 | xargs -n1 sh",
        "find ~/alias -type f -perm -100 | xargs -n1 sh",
    ):
        assert hook_install._classify_companion_handler_command(
            fx_amb, exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
        ) == "ambiguous", fx_amb
        gp_r7 = h_r7 / ".grok" / "hooks" / "tortoise.json"
        r7_doc = json.loads(gp_r7.read_text(encoding="utf-8"))
        r7_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": fx_amb}]}]
        gp_r7.write_text(json.dumps(r7_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_r7, include_inject=True).ok, fx_amb
        assert (r_r7 / "hooks" / "tortoise-session-end.sh").is_file()
    assert hook_install._classify_companion_handler_command(
        "find /tmp -name '*.log' | xargs rm",
        exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
    ) == "foreign"

    # Round-7 #3 (P2): quoted home directory containing glob metacharacters.
    h_glob_home = tmp_path / "home[1]6"
    h_glob_home.mkdir()
    monkeypatch.setenv("HOME", str(h_glob_home))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_glob_home).ok
    r_gh = h_glob_home / ".cursor"
    (h_glob_home / "alias").symlink_to(r_gh)
    gh_cmd = 'exec "$HOME"/ali*s/hoo[[:alpha:]]s/tortoise-session-end.sh'
    assert hook_install._classify_companion_handler_command(
        gh_cmd,
        hook_install._companion_spec_command(layout, end_spec, r_gh),
        end_spec, layout, r_gh, source_dir=h_glob_home / ".grok" / "hooks",
    ) == "ambiguous"
    gp_gh = h_glob_home / ".grok" / "hooks" / "tortoise.json"
    gh_doc = json.loads(gp_gh.read_text(encoding="utf-8"))
    gh_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": gh_cmd}]}]
    gp_gh.write_text(json.dumps(gh_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_glob_home, include_inject=True).ok
    assert (r_gh / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-7 #4 (P2): unrelated find command with `{}` placeholder stays foreign.
    h_find_ok = tmp_path / "r7-find-foreign"
    h_find_ok.mkdir()
    monkeypatch.setenv("HOME", str(h_find_ok))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_find_ok).ok
    r_fok = h_find_ok / ".cursor"
    find_foreign = r"find /tmp/reports -name audit.sh -exec /bin/echo {} \;"
    assert hook_install._classify_companion_handler_command(
        find_foreign,
        hook_install._companion_spec_command(layout, end_spec, r_fok),
        end_spec, layout, r_fok, source_dir=h_find_ok / ".grok" / "hooks",
    ) == "foreign"
    gp_fok = h_find_ok / ".grok" / "hooks" / "tortoise.json"
    fok_doc = json.loads(gp_fok.read_text(encoding="utf-8"))
    fok_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": find_foreign}]}]
    gp_fok.write_text(json.dumps(fok_doc), encoding="utf-8")
    assert install_capture("cursor", home=h_find_ok).ok
    assert hook_install.upgrade_install(r_fok, "cursor", home=h_find_ok).ok
    assert remove_capture("cursor", home=h_find_ok, include_inject=True).ok

    # Round-7 #5 (P2): lone-surrogate home/default roots return structured refusals.
    bad_home_r7 = tmp_path / "bad\ud800"
    valid_custom_r7 = tmp_path / "r7-valid-custom"
    for fn_r7 in (
        hook_install._preflight_record_companion_root,
        hook_install._record_companion_root,
    ):
        ok_r7, err_r7 = fn_r7(bad_home_r7, valid_custom_r7, bad_home_r7 / ".grok")
        assert ok_r7 is False and err_r7 is not None, (fn_r7, ok_r7, err_r7)
    monkeypatch.setenv("GROK_HOME", str(valid_custom_r7))
    bad_det = hook_install.detect_install(bad_home_r7 / ".cursor", "cursor", home=bad_home_r7)
    assert any(f.blocking for f in bad_det), bad_det
    assert hook_install.upgrade_install(
        bad_home_r7 / ".cursor", "cursor", home=bad_home_r7,
    ).refused is not None
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-7 #6 (P2): hooks-paths matches Rust str::trim() (preserves U+001C).
    h_x1c = tmp_path / "r7-x1c-registry"
    h_x1c.mkdir()
    monkeypatch.setenv("HOME", str(h_x1c))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_x1c).ok
    r_x1c = h_x1c / ".cursor"
    gp_x1c = h_x1c / ".grok" / "hooks" / "tortoise.json"
    alias_x1c = h_x1c / "file.cfg\x1c"
    os.link(gp_x1c, alias_x1c)
    (h_x1c / ".grok" / "hooks-paths").write_text(f"{alias_x1c}\n", encoding="utf-8")
    x1c_findings = hook_install.detect_install(r_x1c, "cursor", home=h_x1c)
    assert any(
        f.kind == "settings-unreadable-entry" and f.blocking and "\x1c" in f.detail
        for f in x1c_findings
    ), x1c_findings
    assert not install_capture("cursor", home=h_x1c).ok
    assert hook_install.upgrade_install(r_x1c, "cursor", home=h_x1c).refused is not None
    assert not remove_capture("cursor", home=h_x1c, include_inject=True).ok

    # Round-7 #7 (P3): leading-dot and POSIX digit class rules in parent globs.
    monkeypatch.setenv("HOME", str(h_r7))
    monkeypatch.delenv("GROK_HOME", raising=False)
    for pg_for in (
        "exec ~/*ursor/hooks/tortoise-session-end.sh",
        "exec ~/ali*s/hoo[[:digit:]]s/tortoise-session-end.sh",
        "exec ~/.cursor/hoo[[:digit:]]s/tortoise-session-end.sh",
    ):
        assert hook_install._classify_companion_handler_command(
            pg_for, exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
        ) == "foreign", pg_for

    # Round-7 #8 (P3): dequoted data strings do not trigger ANSI-C checks.
    for dq_for in (
        """echo "abc$'def'" """,
        """echo "x$'y'" """,
        "grep 'abc$' /tmp/log",
        "grep 'abc$' /tmp/file; echo tortoise-session-end",
        """echo "abc$'def'"; echo tortoise-session-end""",
        'echo "abc$\'\\x74ortoise-session-end\'"',
    ):
        assert hook_install._classify_companion_handler_command(
            dq_for.strip(), exp_r7, end_spec, layout, r_r7, source_dir=h_r7 / ".grok" / "hooks",
        ) == "foreign", dq_for
    h_dq = tmp_path / "r7-dq-ansic"
    h_dq.mkdir()
    monkeypatch.setenv("HOME", str(h_dq))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_dq).ok
    gp_dq = h_dq / ".grok" / "hooks" / "tortoise.json"
    dq_doc = json.loads(gp_dq.read_text(encoding="utf-8"))
    dq_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": """echo "abc$'def'" """.strip()}]}]
    gp_dq.write_text(json.dumps(dq_doc), encoding="utf-8")
    assert install_capture("cursor", home=h_dq).ok
    assert hook_install.upgrade_install(h_dq / ".cursor", "cursor", home=h_dq).ok
    assert remove_capture("cursor", home=h_dq, include_inject=True).ok

    # Workspace-cwd parity (`runner_command.rs:218`): shell hooks (`sh -c`) run
    # with cwd = ctx.workspace_root (unknown at static-check time), not
    # source_dir. Direct non-shell hooks continue resolving against source_dir.
    h_wscwd = tmp_path / "r8-workspace-cwd"
    h_wscwd.mkdir()
    monkeypatch.setenv("HOME", str(h_wscwd))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_wscwd).ok
    r_wscwd = h_wscwd / ".cursor"
    exp_wscwd = hook_install._companion_spec_command(layout, end_spec, r_wscwd)
    src_wscwd = h_wscwd / ".grok" / "hooks"
    for cwd_amb_cmd, cwd_amb_env in (
        ("exec tortoise-session-end.sh", {"PATH": ".cursor/hooks"}),
        ("exec tortoise-session-end.sh", {"PATH": ":/usr/bin"}),
        ("exec tortoise-session-{end,other}.sh", {"PATH": ".cursor/hooks"}),
        ("exec tortoise-session-{end,other}.sh", {"PATH": ":/usr/bin"}),
        ("exec ~/.cursor/hooks/tortoise-session-end.sh", {"HOME": "."}),
        ("exec $HOME/.cursor/hooks/tortoise-session-end.sh", {"HOME": "."}),
        ("exec ~/hooks/tortoise-session-end.sh", {"HOME": ".cursor"}),
        ("exec .cursor/hooks/tortoise-session-end.sh", None),
        ("exec ./tortoise-session-end.sh", None),
        ("exec .cursor/hooks/tortoise-session-{end,other}.sh", None),
        ("exec .cursor/hooks/tortoise-session-en?.sh", None),
        ("exec .cursor/hooks/*.sh", None),
        ("exec .cursor/hoo[[:alpha:]]s/tortoise-session-end.sh", None),
    ):
        assert hook_install._classify_companion_handler_command(
            cwd_amb_cmd,
            exp_wscwd,
            end_spec,
            layout,
            r_wscwd,
            handler_env=cwd_amb_env,
            source_dir=src_wscwd,
        ) == "ambiguous", (cwd_amb_cmd, cwd_amb_env)
    gp_wscwd = src_wscwd / "tortoise.json"
    wscwd_doc = json.loads(gp_wscwd.read_text(encoding="utf-8"))
    wscwd_doc["hooks"]["Stop"] = [{
        "hooks": [{
            "type": "command",
            "command": "exec tortoise-session-end.sh",
            "env": {"PATH": ":/usr/bin"},
        }],
    }]
    gp_wscwd.write_text(json.dumps(wscwd_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_wscwd, include_inject=True).ok
    assert (r_wscwd / "hooks" / "tortoise-session-end.sh").is_file()
    for cwd_for_cmd, cwd_for_env in (
        ("exec audit.sh", {"PATH": ".:/usr/bin"}),
        ("exec audit-{1..3}.sh", {"PATH": ".:/usr/bin"}),
        ("echo *.sh", {"PATH": ".:/usr/bin"}),
        ("find /tmp -name '*.log' -delete", {"PATH": ".:/usr/bin"}),
        ("echo ~/notes.txt", {"HOME": "."}),
        ("exec ~/.cursor/hooks/audit.sh", {"HOME": "."}),
        ("ls ./scripts/*.sh", None),
        ("ls ./*.sh", None),
        ("exec ./scripts/audit.sh", None),
        ("exec .cursor/hooks/audit-{1..3}.sh", None),
        ("hooks/tortoise-session-end.sh", None),
        ("$S", {"S": "tortoise-session-end.sh", "PATH": ":/usr/bin"}),
    ):
        assert hook_install._classify_companion_handler_command(
            cwd_for_cmd,
            exp_wscwd,
            end_spec,
            layout,
            r_wscwd,
            handler_env=cwd_for_env,
            source_dir=src_wscwd,
        ) == "foreign", (cwd_for_cmd, cwd_for_env)

    # Round-8 #1 (P2): preserve explicit handler PWD/OLDPWD during load-time
    # expansion while keeping dynamic/unexpanded PWD conservative.
    end_wscwd = str(r_wscwd / "hooks" / "tortoise-session-end.sh")
    for env_amb_cmd, env_amb_map in (
        ("$OLDPWD", {"OLDPWD": end_wscwd}),
        ("$PWD", {"PWD": end_wscwd}),
        ('exec "${OLDPWD:-/fallback}"', {"OLDPWD": end_wscwd}),
        ('exec "$PWD/../../.cursor/hooks/tortoise-session-end.sh"', None),
    ):
        assert hook_install._classify_companion_handler_command(
            env_amb_cmd,
            exp_wscwd,
            end_spec,
            layout,
            r_wscwd,
            handler_env=env_amb_map,
            source_dir=src_wscwd,
        ) == "ambiguous", (env_amb_cmd, env_amb_map)
        wscwd_doc["hooks"]["Stop"] = [{
            "hooks": [
                {"type": "command", "command": env_amb_cmd, **({"env": env_amb_map} if env_amb_map else {})},
            ],
        }]
        gp_wscwd.write_text(json.dumps(wscwd_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_wscwd, include_inject=True).ok, env_amb_cmd
        assert (r_wscwd / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-8 #2 (P2): options following bash -c still extract the ANSI-C payload.
    enc_wscwd = "".join(
        f"\\x{ord(ch):02x}"
        for ch in end_wscwd
    )
    for bash_c_cmd in (
        f"bash -c -- \"$'{enc_wscwd}'\"",
        f"bash -c -e \"$'{enc_wscwd}'\"",
        f"bash -c -o errexit \"$'{enc_wscwd}'\"",
        f"bash -c -O extglob \"$'{enc_wscwd}'\"",
        f"bash -c -x \"$'{enc_wscwd}'\"",
        f"bash -c -u \"$'{enc_wscwd}'\"",
    ):
        assert hook_install._classify_companion_handler_command(
            bash_c_cmd,
            exp_wscwd,
            end_spec,
            layout,
            r_wscwd,
            source_dir=src_wscwd,
        ) == "ambiguous", bash_c_cmd
        wscwd_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": bash_c_cmd}]}]
        gp_wscwd.write_text(json.dumps(wscwd_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_wscwd, include_inject=True).ok, bash_c_cmd
        assert (r_wscwd / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-8 #3 (P2): workspace-relative executable globs and bare globs with
    # relative PATH entries fail closed.
    for ws_glob_cmd, ws_glob_env in (
        ("exec ali*/hooks/tortoise-session-end.sh", None),
        ("exec ./hooks/*.sh", None),
        ("exec tortoise-session-en?.sh", {"PATH": ":/usr/bin:/bin"}),
    ):
        assert hook_install._classify_companion_handler_command(
            ws_glob_cmd,
            exp_wscwd,
            end_spec,
            layout,
            r_wscwd,
            handler_env=ws_glob_env,
            source_dir=src_wscwd,
        ) == "ambiguous", (ws_glob_cmd, ws_glob_env)
        wscwd_doc["hooks"]["Stop"] = [{
            "hooks": [
                {"type": "command", "command": ws_glob_cmd, **({"env": ws_glob_env} if ws_glob_env else {})},
            ],
        }]
        gp_wscwd.write_text(json.dumps(wscwd_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_wscwd, include_inject=True).ok, ws_glob_cmd
        assert (r_wscwd / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-8 #4 (P2): workspace sentinels escaping via `..` fail closed while
    # ordinary workspace-local paths and unrelated scripts stay foreign.
    for esc_cmd in (
        'exec "$GROK_WORKSPACE_ROOT"/../.cursor/hooks/tortoise-session-end.sh',
        'exec "$GROK_WORKSPACE_ROOT"/../.cursor/hooks/tortoise-session-en?.sh',
        'exec "$CLAUDE_PROJECT_DIR"/../.cursor/hooks/tortoise-session-end.sh',
    ):
        assert hook_install._classify_companion_handler_command(
            esc_cmd, exp_wscwd, end_spec, layout, r_wscwd, source_dir=src_wscwd,
        ) == "ambiguous", esc_cmd
        wscwd_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": esc_cmd}]}]
        gp_wscwd.write_text(json.dumps(wscwd_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_wscwd, include_inject=True).ok, esc_cmd
        assert (r_wscwd / "hooks" / "tortoise-session-end.sh").is_file()
    for esc_for_cmd in (
        "$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh",
        'exec "$GROK_WORKSPACE_ROOT"/../.cursor/hooks/audit.sh',
    ):
        assert hook_install._classify_companion_handler_command(
            esc_for_cmd, exp_wscwd, end_spec, layout, r_wscwd, source_dir=src_wscwd,
        ) == "foreign", esc_for_cmd

    # Round-8 #5 (P2): unrelated read-only commands and printed `bash -c` data
    # stay foreign across install, upgrade, and remove; workspace `find -exec sh`
    # remains ambiguous.
    assert hook_install._classify_companion_handler_command(
        r"find . -name '*.sh' -exec sh {} \;",
        exp_wscwd, end_spec, layout, r_wscwd, source_dir=src_wscwd,
    ) == "ambiguous"
    for ro_idx, ro_for_cmd in enumerate((
        "find /tmp/reports -name '*.sh' -print",
        r"find /tmp/reports -name '*.sh' -exec /bin/echo {} \;",
        "find . -name '*.sh' -print",
        "cd /tmp/reports && ls *",
        "printf '%s\\n' bash -c \"$'tortoise-session-en\\x64.sh'\"",
    )):
        h_ro = tmp_path / f"r8-ro-{ro_idx}"
        h_ro.mkdir()
        monkeypatch.setenv("HOME", str(h_ro))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_ro).ok
        r_ro = h_ro / ".cursor"
        gp_ro = h_ro / ".grok" / "hooks" / "tortoise.json"
        ro_handler = {"type": "command", "command": ro_for_cmd}
        ro_doc = json.loads(gp_ro.read_text(encoding="utf-8"))
        ro_doc["hooks"]["Stop"] = [{"hooks": [ro_handler]}]
        gp_ro.write_text(json.dumps(ro_doc), encoding="utf-8")
        assert hook_install._classify_companion_handler_command(
            ro_for_cmd,
            hook_install._companion_spec_command(layout, end_spec, r_ro),
            end_spec, layout, r_ro, source_dir=h_ro / ".grok" / "hooks",
        ) == "foreign", ro_for_cmd
        assert install_capture("cursor", home=h_ro).ok, ro_for_cmd
        assert hook_install.upgrade_install(r_ro, "cursor", home=h_ro).ok, ro_for_cmd
        assert remove_capture("cursor", home=h_ro, include_inject=True).ok, ro_for_cmd
        assert json.loads(gp_ro.read_text(encoding="utf-8")) == {
            "hooks": {"Stop": [{"hooks": [ro_handler]}]},
        }, ro_for_cmd

    # Round-8 #6 (P3): embedded NUL rejects cleanly before filesystem calls.
    bad_nul_home = tmp_path / "bad\x00"
    valid_nul_custom = tmp_path / "r8-valid-custom"
    for fn_r8 in (
        hook_install._preflight_record_companion_root,
        hook_install._record_companion_root,
    ):
        ok_r8, err_r8 = fn_r8(bad_nul_home, valid_nul_custom, bad_nul_home / ".grok")
        assert ok_r8 is False and err_r8 is not None, (fn_r8, ok_r8, err_r8)
    monkeypatch.setenv("GROK_HOME", str(valid_nul_custom))
    nul_det = hook_install.detect_install(bad_nul_home / ".cursor", "cursor", home=bad_nul_home)
    assert any(f.blocking for f in nul_det), nul_det
    assert hook_install.upgrade_install(
        bad_nul_home / ".cursor", "cursor", home=bad_nul_home,
    ).refused is not None
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-9 Regression 1: input redirection feeding a shell stays ambiguous.
    h_r9 = tmp_path / "r9-suite"
    h_r9.mkdir()
    monkeypatch.setenv("HOME", str(h_r9))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r9).ok
    r_r9 = h_r9 / ".cursor"
    gp_r9 = h_r9 / ".grok" / "hooks" / "tortoise.json"
    end_r9 = str(r_r9 / "hooks" / "tortoise-session-end.sh")
    exp_r9 = hook_install._companion_spec_command(layout, end_spec, r_r9)
    src_r9 = h_r9 / ".grok" / "hooks"
    r9_redir_cmd = "sh < .cursor/hooks/tortoise-session-end.sh"
    assert hook_install._classify_companion_handler_command(
        r9_redir_cmd, exp_r9, end_spec, layout, r_r9, source_dir=src_r9,
    ) == "ambiguous"
    assert hook_install._classify_companion_handler_command(
        "cat < .cursor/hooks/tortoise-session-end.sh",
        exp_r9, end_spec, layout, r_r9, source_dir=src_r9,
    ) == "foreign"
    r9_doc = json.loads(gp_r9.read_text(encoding="utf-8"))
    r9_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": r9_redir_cmd}]}]
    gp_r9.write_text(json.dumps(r9_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_r9, include_inject=True).ok
    assert (r_r9 / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-9 Regression 2: `find ~ -type f -print` stays foreign across all ops.
    h_fp = tmp_path / "r9-find-print"
    h_fp.mkdir()
    monkeypatch.setenv("HOME", str(h_fp))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_fp).ok
    r_fp = h_fp / ".cursor"
    gp_fp = h_fp / ".grok" / "hooks" / "tortoise.json"
    fp_handler = {"type": "command", "command": "find ~ -type f -print"}
    fp_doc = json.loads(gp_fp.read_text(encoding="utf-8"))
    fp_doc["hooks"]["Stop"] = [{"hooks": [fp_handler]}]
    gp_fp.write_text(json.dumps(fp_doc), encoding="utf-8")
    assert not any(
        f.blocking and f.kind == "settings-unreadable-entry"
        for f in hook_install.detect_install(r_fp, "cursor", home=h_fp)
    )
    assert install_capture("cursor", home=h_fp).ok
    assert hook_install.upgrade_install(r_fp, "cursor", home=h_fp).ok
    assert remove_capture("cursor", home=h_fp, include_inject=True).ok
    assert json.loads(gp_fp.read_text(encoding="utf-8")) == {
        "hooks": {"Stop": [{"hooks": [fp_handler]}]},
    }

    # Round-9 Regression 3: ANSI-C decoding is tied to the actual stdin producer.
    enc_r9 = "".join(f"\\x{ord(ch):02x}" for ch in end_r9)
    for r9_stdin_amb in (
        f"printf '%s\\n' \"$'{enc_r9}'\" | bash",
        f"bash <<< \"$'{enc_r9}'\"",
    ):
        assert hook_install._classify_companion_handler_command(
            r9_stdin_amb, exp_r9, end_spec, layout, r_r9, source_dir=src_r9,
        ) == "ambiguous", r9_stdin_amb
    for r9_stdin_for in (
        "printf '%s\\n' \"$'tortoise-session-en\\x64.sh'\"; bash /dev/null",
        "printf '%s\\n' \"$'tortoise-session-en\\x64.sh'\" | bash /dev/null",
    ):
        h_sf = tmp_path / f"r9-stdin-for-{abs(len(r9_stdin_for))}"
        h_sf.mkdir()
        monkeypatch.setenv("HOME", str(h_sf))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_sf).ok
        r_sf = h_sf / ".cursor"
        gp_sf = h_sf / ".grok" / "hooks" / "tortoise.json"
        sf_handler = {"type": "command", "command": r9_stdin_for}
        sf_doc = json.loads(gp_sf.read_text(encoding="utf-8"))
        sf_doc["hooks"]["Stop"] = [{"hooks": [sf_handler]}]
        gp_sf.write_text(json.dumps(sf_doc), encoding="utf-8")
        assert hook_install._classify_companion_handler_command(
            r9_stdin_for,
            hook_install._companion_spec_command(layout, end_spec, r_sf),
            end_spec, layout, r_sf, source_dir=h_sf / ".grok" / "hooks",
        ) == "foreign", r9_stdin_for
        assert install_capture("cursor", home=h_sf).ok, r9_stdin_for
        assert hook_install.upgrade_install(r_sf, "cursor", home=h_sf).ok, r9_stdin_for
        assert remove_capture("cursor", home=h_sf, include_inject=True).ok, r9_stdin_for

    # Round-9 Gaps 1 & 2: find negation, OR-branches, -iname, and bare $GROK_WORKSPACE_ROOT.
    monkeypatch.setenv("HOME", str(h_r9))
    monkeypatch.delenv("GROK_HOME", raising=False)
    for r9_find_amb in (
        r"find ~ -type f ! -name '*.log' -perm -100 -exec {} \;",
        r"find ~ -path '*/.git' -prune -o -type f -perm -100 -exec {} \;",
        r"find ~ -iname 'TORTOISE-*.SH' -exec {} \;",
        r'find "$GROK_WORKSPACE_ROOT" -type f -perm -100 -exec {} \;',
    ):
        assert hook_install._classify_companion_handler_command(
            r9_find_amb, exp_r9, end_spec, layout, r_r9, source_dir=src_r9,
        ) == "ambiguous", r9_find_amb
        r9_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": r9_find_amb}]}]
        gp_r9.write_text(json.dumps(r9_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_r9, include_inject=True).ok, r9_find_amb
        assert (r_r9 / "hooks" / "tortoise-session-end.sh").is_file()
    # Explicit case-sensitive check for -iname (matches Linux ext4 behavior on macOS).
    assert hook_install._find_command_can_execute_script(
        r"find ~ -iname 'TORTOISE-*.SH' -exec {} \;",
        end_spec.name,
        {str(r_r9 / "hooks")},
        None,
        set(),
        (str(h_r9),),
        src_r9,
        fs_case_insensitive=False,
    ) is True
    # Direct check for expanded bare workspace sentinel root.
    assert hook_install._find_command_can_execute_script(
        r"find __GROK_RUNTIME_SET__ -type f -perm -100 -exec {} \;",
        end_spec.name,
        {str(r_r9 / "hooks")},
        None,
        set(),
        (str(h_r9),),
        src_r9,
        fs_case_insensitive=False,
    ) is True

    # Round-9 Gap 3: shell script operands resolve relative to cwd regardless of PATH.
    for r9_op_amb in (
        "bash tortoise-session-end.sh",
        "sh tortoise-session-en?.sh",
        "sh < tortoise-session-end.sh",
    ):
        assert hook_install._classify_companion_handler_command(
            r9_op_amb, exp_r9, end_spec, layout, r_r9,
            handler_env={"PATH": "/usr/bin:/bin"},
            source_dir=src_r9,
        ) == "ambiguous", r9_op_amb
        r9_doc["hooks"]["Stop"] = [{
            "hooks": [{
                "type": "command",
                "command": r9_op_amb,
                "env": {"PATH": "/usr/bin:/bin"},
            }],
        }]
        gp_r9.write_text(json.dumps(r9_doc), encoding="utf-8")
        assert not remove_capture("cursor", home=h_r9, include_inject=True).ok, r9_op_amb
        assert (r_r9 / "hooks" / "tortoise-session-end.sh").is_file()
    for r9_op_for in ("sh audit.sh", "bash /dev/null"):
        assert hook_install._classify_companion_handler_command(
            r9_op_for, exp_r9, end_spec, layout, r_r9,
            handler_env={"PATH": "/usr/bin:/bin"},
            source_dir=src_r9,
        ) == "foreign", r9_op_for

    # Round-9 Gap 4: nested `sh -c "bash -c \"$'<hex>'\""` extracts recursively.
    r9_nested_cmd = f"sh -c \"bash -c \\\"$'{enc_r9}'\\\"\""
    assert hook_install._classify_companion_handler_command(
        r9_nested_cmd, exp_r9, end_spec, layout, r_r9, source_dir=src_r9,
    ) == "ambiguous"
    r9_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": r9_nested_cmd}]}]
    gp_r9.write_text(json.dumps(r9_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_r9, include_inject=True).ok
    assert (r_r9 / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-9 Gap 5: discoverable independent copies (st_nlink == 1) refuse remove.
    for copy_mode in ("backup-json", "hooks-paths-cfg"):
        h_cp = tmp_path / f"r9-copy-{copy_mode}"
        h_cp.mkdir()
        monkeypatch.setenv("HOME", str(h_cp))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_cp).ok
        gp_cp = h_cp / ".grok" / "hooks" / "tortoise.json"
        if copy_mode == "backup-json":
            copy_dst = gp_cp.parent / "backup.json"
            shutil.copy2(gp_cp, copy_dst)
            assert os.lstat(copy_dst).st_nlink == 1
        else:
            copy_dst = h_cp / "extra.cfg"
            shutil.copy2(gp_cp, copy_dst)
            assert os.lstat(copy_dst).st_nlink == 1
            (h_cp / ".grok" / "hooks-paths").write_text(f"{copy_dst}\n", encoding="utf-8")
        res_cp = remove_capture("cursor", home=h_cp, include_inject=True)
        assert not res_cp.ok, (copy_mode, res_cp)
        assert (h_cp / ".cursor" / "hooks" / "tortoise-session-end.sh").is_file()
        copy_dst.unlink()
        if copy_mode == "backup-json":
            (gp_cp.parent / "other-tool.json").write_text(json.dumps({
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/bin/other-tool"}]}]},
            }), encoding="utf-8")
        else:
            (h_cp / ".grok" / "hooks-paths").unlink()
        assert remove_capture("cursor", home=h_cp, include_inject=True).ok, copy_mode

    # Round-9 Gap 6: external symlink pointing at installed script classifies ambiguous.
    h_ext = tmp_path / "r9-ext-symlink"
    h_ext.mkdir()
    monkeypatch.setenv("HOME", str(h_ext))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_ext).ok
    r_ext = h_ext / ".cursor"
    gp_ext = h_ext / ".grok" / "hooks" / "tortoise.json"
    ext_wrapper = h_ext / "wrapper.sh"
    ext_wrapper.symlink_to(r_ext / "hooks" / "tortoise-session-end.sh")
    assert hook_install._classify_companion_handler_command(
        str(ext_wrapper),
        hook_install._companion_spec_command(layout, end_spec, r_ext),
        end_spec, layout, r_ext, source_dir=h_ext / ".grok" / "hooks",
    ) == "ambiguous"
    ext_doc = json.loads(gp_ext.read_text(encoding="utf-8"))
    ext_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": str(ext_wrapper)}]}]
    gp_ext.write_text(json.dumps(ext_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_ext, include_inject=True).ok
    assert (r_ext / "hooks" / "tortoise-session-end.sh").is_file()

    # Round-9 Gap 7A: explicit --dir upgrade (home=None) and target-home remove serialize.
    h_up_race = tmp_path / "r9-upgrade-remove-race"
    h_up_race.mkdir()
    h_other_env = tmp_path / "r9-other-env-home"
    h_other_env.mkdir()
    monkeypatch.setenv("HOME", str(h_up_race))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_up_race).ok
    r_race = h_up_race / ".cursor"
    gp_race = h_up_race / ".grok" / "hooks" / "tortoise.json"
    gp_race.unlink()
    monkeypatch.setenv("HOME", str(h_other_env))
    up_entered = threading.Event()
    up_release = threading.Event()
    rm_done = threading.Event()
    orig_write_atomic = hook_install._atomic_write_text
    up_results: list[object] = []
    rm_results: list[object] = []

    def _paused_upgrade_write(path, content, *args, **kwargs):
        if Path(path) == gp_race and not up_entered.is_set():
            up_entered.set()
            assert up_release.wait(timeout=10), "timed out waiting for upgrade release"
        return orig_write_atomic(path, content, *args, **kwargs)

    with monkeypatch.context() as mp_race:
        mp_race.setattr(hook_install, "_atomic_write_text", _paused_upgrade_write)
        t_up = threading.Thread(
            target=lambda: up_results.append(hook_install.upgrade_install(r_race, "cursor")),
        )
        t_up.start()
        assert up_entered.wait(timeout=10)
        t_rm = threading.Thread(
            target=lambda: (
                rm_results.append(remove_capture("cursor", home=h_up_race, include_inject=True)),
                rm_done.set(),
            ),
        )
        t_rm.start()
        assert not rm_done.wait(timeout=0.3), "remove bypassed upgrade target lock"
        up_release.set()
        t_up.join(timeout=10)
        t_rm.join(timeout=10)
    assert up_results and up_results[0].ok, up_results
    assert rm_results and rm_results[0].ok, rm_results
    assert not gp_race.exists()
    assert not (r_race / "hooks" / "tortoise-session-end.sh").exists()

    # Round-9 Gap 7B: two separate homes sharing one custom GROK_HOME serialize cleanly.
    from tortoise import capture_install

    h_sh_a = tmp_path / "r9-shared-a"
    h_sh_b = tmp_path / "r9-shared-b"
    shared_grok = tmp_path / "r9-shared-grok"
    h_sh_a.mkdir()
    h_sh_b.mkdir()
    monkeypatch.setenv("GROK_HOME", str(shared_grok))
    shared_entered = threading.Event()
    shared_release = threading.Event()
    shared_b_done = threading.Event()
    orig_atomic_bytes = capture_install._atomic_bytes
    sh_res: list[object] = []

    def _paused_shared_write(dst, data, mode):
        if Path(dst) == shared_grok / "hooks" / "tortoise.json" and not shared_entered.is_set():
            shared_entered.set()
            assert shared_release.wait(timeout=10), "timed out waiting for shared GROK_HOME release"
        return orig_atomic_bytes(dst, data, mode)

    with monkeypatch.context() as mp_sh:
        mp_sh.setattr(capture_install, "_atomic_bytes", _paused_shared_write)
        t_a = threading.Thread(target=lambda: sh_res.append(install_capture("cursor", home=h_sh_a)))
        t_a.start()
        assert shared_entered.wait(timeout=10)
        t_b = threading.Thread(
            target=lambda: (
                sh_res.append(install_capture("cursor", home=h_sh_b)),
                shared_b_done.set(),
            ),
        )
        t_b.start()
        assert not shared_b_done.wait(timeout=0.3), "second home bypassed shared GROK_HOME lock"
        shared_release.set()
        t_a.join(timeout=15)
        t_b.join(timeout=15)
    assert len(sh_res) == 2 and all(r.ok for r in sh_res), sh_res
    shared_doc = json.loads((shared_grok / "hooks" / "tortoise.json").read_text(encoding="utf-8"))
    shared_cmds = {
        h.get("command")
        for groups in shared_doc.get("hooks", {}).values()
        for g in groups
        for h in g.get("hooks", [])
    }
    assert str(h_sh_a / ".cursor" / "hooks" / "tortoise-session-end.sh") in shared_cmds, shared_cmds
    assert str(h_sh_b / ".cursor" / "hooks" / "tortoise-session-end.sh") in shared_cmds, shared_cmds
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-10: removal must not refuse because an unrelated candidate companion
    # root cannot hold a registration (non-dir ~/.grok or read-only empty root).
    h_rl1 = tmp_path / "r10-grok-is-file"
    h_rl1.mkdir()
    monkeypatch.setenv("HOME", str(h_rl1))
    (h_rl1 / ".grok").write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "r10-custom-1"))
    assert install_capture("cursor", home=h_rl1).ok
    assert remove_capture("cursor", home=h_rl1, include_inject=True).ok
    monkeypatch.delenv("GROK_HOME", raising=False)

    h_rl2 = tmp_path / "r10-grok-readonly"
    h_rl2.mkdir()
    monkeypatch.setenv("HOME", str(h_rl2))
    (h_rl2 / ".grok").mkdir()
    (h_rl2 / ".grok").chmod(0o555)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "r10-custom-2"))
    assert install_capture("cursor", home=h_rl2).ok
    try:
        assert remove_capture("cursor", home=h_rl2, include_inject=True).ok
    finally:
        (h_rl2 / ".grok").chmod(0o755)
        monkeypatch.delenv("GROK_HOME", raising=False)

    h_rl3 = tmp_path / "r10-recorded-readonly"
    h_rl3.mkdir()
    rec_dir = tmp_path / "r10-recorded-root"
    monkeypatch.setenv("HOME", str(h_rl3))
    monkeypatch.setenv("GROK_HOME", str(rec_dir))
    assert install_capture("cursor", home=h_rl3).ok
    (rec_dir / "hooks" / "tortoise.json").unlink()
    (rec_dir / "hooks").rmdir()
    rec_dir.chmod(0o555)
    try:
        assert remove_capture("cursor", home=h_rl3, include_inject=True).ok
        assert not (h_rl3 / hook_install.COMPANION_ROOTS_RELPATH).exists()
    finally:
        rec_dir.chmod(0o755)
        monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-11: detect/install/upgrade agree with remove on discoverable copies
    # and secondary-root companion state.
    h_cp = tmp_path / "r11-discoverable-copy"
    h_cp.mkdir()
    monkeypatch.setenv("HOME", str(h_cp))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_cp).ok
    gp_cp = h_cp / ".grok" / "hooks" / "tortoise.json"
    (gp_cp.parent / "backup.json").write_text(
        gp_cp.read_text(encoding="utf-8"), encoding="utf-8")
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_cp / ".cursor", "cursor", home=h_cp)
    )
    assert not install_capture("cursor", home=h_cp).ok
    assert hook_install.upgrade_install(
        h_cp / ".cursor", "cursor", home=h_cp).refused is not None
    (gp_cp.parent / "backup.json").unlink()
    assert install_capture("cursor", home=h_cp).ok

    h_sec = tmp_path / "r11-secondary-root"
    h_sec.mkdir()
    monkeypatch.setenv("HOME", str(h_sec))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "r11-custom"))
    assert install_capture("cursor", home=h_sec).ok
    dg_sec = h_sec / ".grok" / "hooks"
    dg_sec.mkdir(parents=True, exist_ok=True)
    (dg_sec / "TORTOISE.JSON").write_text(json.dumps({
        "hooks": {"Stop": [{"hooks": [{
            "type": "command", "command": "/bin/foreign",
        }]}]},
    }), encoding="utf-8")
    sec_findings = hook_install.detect_install(h_sec / ".cursor", "cursor", home=h_sec)
    assert any(
        f.blocking and f.source == "companion"
        and f.kind == "settings-unreadable-entry" for f in sec_findings
    ), sec_findings
    assert not install_capture("cursor", home=h_sec).ok
    assert hook_install.upgrade_install(
        h_sec / ".cursor", "cursor", home=h_sec).refused is not None
    (dg_sec / "TORTOISE.JSON").unlink()

    # An inactive secondary-root canonical file holding only foreign handlers is
    # not a removal refusal, so detect/install/upgrade must not report it.
    (dg_sec / "tortoise.json").write_text(json.dumps({
        "hooks": {"Stop": [{"hooks": [{
            "type": "command", "command": "/bin/foreign-stop",
        }]}]},
    }), encoding="utf-8")
    sec_inactive = hook_install.detect_install(
        h_sec / ".cursor", "cursor", home=h_sec)
    assert not any(
        f.blocking and f.source == "companion" for f in sec_inactive
    ), sec_inactive
    assert install_capture("cursor", home=h_sec).ok
    assert hook_install.upgrade_install(
        h_sec / ".cursor", "cursor", home=h_sec).ok

    # Secondary wrong-case symlink variant and symlinked root parity, plus
    # the dotfiles ``~/.grok -> $GROK_HOME`` layout staying valid.
    (dg_sec / "tortoise.json").unlink()
    tgt_sec = h_sec / "target-sec.json"
    tgt_sec.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    os.symlink(tgt_sec, dg_sec / "Tortoise.json")
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_sec / ".cursor", "cursor", home=h_sec)
    )
    assert not install_capture("cursor", home=h_sec).ok
    assert hook_install.upgrade_install(
        h_sec / ".cursor", "cursor", home=h_sec).refused is not None
    (dg_sec / "Tortoise.json").unlink()
    monkeypatch.delenv("GROK_HOME", raising=False)

    h_df = tmp_path / "r11-dotfiles-grok"
    h_df.mkdir()
    real_df = h_df / "realgrok"
    real_df.mkdir()
    os.symlink(real_df, h_df / ".grok")
    monkeypatch.setenv("HOME", str(h_df))
    monkeypatch.setenv("GROK_HOME", str(real_df))
    assert install_capture("cursor", home=h_df).ok
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_df / ".cursor", "cursor", home=h_df)
    )
    assert install_capture("cursor", home=h_df).ok
    assert hook_install.upgrade_install(
        h_df / ".cursor", "cursor", home=h_df).ok
    assert remove_capture("cursor", home=h_df, include_inject=True).ok
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Resolution of a `~nosuchuser` home never raises out of detect/upgrade.
    assert isinstance(hook_install.detect_install(
        h_sec / ".cursor", "cursor", home=Path("~nosuchuser")), list)
    assert hook_install.upgrade_install(
        h_sec / ".cursor", "cursor", home=Path("~nosuchuser")).refused is not None

    # Removal with an unrelated symlinked ~/.grok target creates no lock there.
    h_sy = tmp_path / "r11-symlink-root"
    h_sy.mkdir()
    outside_sy = tmp_path / "r11-outside-grok"
    outside_sy.mkdir()
    monkeypatch.setenv("HOME", str(h_sy))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "r11-custom-sy"))
    assert install_capture("cursor", home=h_sy).ok
    os.symlink(outside_sy, h_sy / ".grok")
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert remove_capture("cursor", home=h_sy, include_inject=True).ok
    assert not (outside_sy / ".tortoise-hooks.lock").exists()

    # Round-12: a bad per-companion target lock is reported by detect and
    # refused by dry-run removal like the live run.
    h_tl = tmp_path / "r12-target-lock"
    h_tl.mkdir()
    monkeypatch.setenv("HOME", str(h_tl))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_tl).ok
    tlock_tl = h_tl / ".grok" / hook_install.COMPANION_TARGET_LOCK_NAME
    tlock_tl.unlink(missing_ok=True)
    tlock_tl.symlink_to(h_tl / "target-file")
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_tl / ".cursor", "cursor", home=h_tl)
    )
    dry_tl = remove_capture("cursor", home=h_tl, dry_run=True, include_inject=True)
    assert not dry_tl.ok, dry_tl
    assert not remove_capture("cursor", home=h_tl, include_inject=True).ok
    tlock_tl.unlink()

    # Hard-link alias of the managed script under another basename is ours.
    h_hl2 = tmp_path / "r12-hardlink-script-alias"
    h_hl2.mkdir()
    monkeypatch.setenv("HOME", str(h_hl2))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_hl2).ok
    os.link(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / ".cursor" / "hooks" / "audit-hard.sh",
    )
    assert hook_install._classify_companion_handler_command(
        "exec ~/.cursor/hooks/audit-hard.sh",
        hook_install._companion_spec_command(
            layout, end_spec, h_hl2 / ".cursor"),
        end_spec,
        layout,
        h_hl2 / ".cursor",
        source_dir=h_hl2 / ".grok" / "hooks",
    ) == "ambiguous"
    os.symlink(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / "mywrap",
    )
    os.link(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / "hardwrap",
    )
    os.symlink(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / "my:tag:wrap",
    )
    os.symlink(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / "my wrap",
    )
    _wrapper_hl2 = h_hl2 / "wrapper"
    _wrapper_hl2.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
    _wrapper_hl2.chmod(0o755)
    (h_hl2 / "work").mkdir()
    _S_hl = str(h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh")
    _hexS = "".join(f"\\x{ord(c):02x}" for c in _S_hl)
    _uS = "".join(f"\\u{ord(c):04x}" for c in _S_hl)
    _octS = "".join(f"\\{ord(c):03o}" for c in _S_hl)
    _oct0S = "".join(f"\\0{ord(c):03o}" for c in _S_hl)
    _q = "'"
    for _esc_cmd in (
        'exec "$(echo -e ' + _q + _hexS + _q + ')"',
        'exec "$(echo -en ' + _q + _octS + _q + ')"',
        'exec "$(printf ' + _q + _uS + _q + ')"',
        'exec "$(printf \'%b\' ' + _q + _uS + _q + ')"',
        'exec "$(printf \'%s\' $' + _q + _hexS + _q + ')"',
        'exec "$(echo $' + _q + _hexS + _q + ')"',
        'echo -e ' + _q + _hexS + _q + ' | sh',
        'printf ' + _q + _octS + '\\n' + _q + ' | sh',
        'printf ' + _q + '%b\\n' + _q + ' ' + _q + _octS + _q + ' | sh',
        'echo -e ' + _q + _hexS + _q + ' | xargs sh',
        'printf ' + _q + '%b' + _q + ' ' + _q + _oct0S + _q + ' | sh',
        'eval "echo -e ' + _q + _hexS + _q + ' | sh"',
        'eval "sh -c $' + _q + _hexS + _q + '"',
        'for P in ~/mywrap; do sh -c "$P"; done',
        'P=$(echo ~/mywrap); sh -c "$P"',
        'read P <<< ~/mywrap; sh -c "$P"',
        'printf -v P ' + _q + '%s' + _q + ' ~/mywrap; sh -c "$P"',
        'printf -v P ' + _q + _hexS + _q + '; sh -c "$P"',
        'printf -v P "%s%s" "$HOME/.cursor/hooks/tortoise-" "session-end.sh"; exec "$P"',
        'A=("$HOME/.cursor/hooks/tortoise-" "session-end.sh"); IFS=; exec "${A[*]}"',
        'flock -n /tmp/tortoise.lock ~/.cursor/hooks/audit-hard.sh',
        'ionice ~/.cursor/hooks/audit-hard.sh',
        'su -c ' + _q + 'exec ~/.cursor/hooks/audit-hard.sh' + _q,
        'trap ' + _q + 'exec ~/.cursor/hooks/audit-hard.sh' + _q + ' EXIT',
        'exec "$(printf %b ' + _q + _oct0S + _q + ')"',
        'printf %b ' + _q + _oct0S + _q + ' | xargs sh',
        "exec \"$(printf %s " + " ".join(shlex.quote(c) for c in _S_hl) + ")\"",
        'sudo --user root ~/.cursor/hooks/audit-hard.sh',
        'ionice --class 3 ~/.cursor/hooks/audit-hard.sh',
        'flock /tmp/x.lock -c ~/.cursor/hooks/audit-hard.sh',
        'runuser -u root ~/.cursor/hooks/audit-hard.sh',
        'taskset 1 ~/.cursor/hooks/audit-hard.sh',
        'chrt 1 ~/.cursor/hooks/audit-hard.sh',
        'watch ~/.cursor/hooks/audit-hard.sh',
        'firejail ~/.cursor/hooks/audit-hard.sh',
        'bash -c "$(cat ~/mywrap)"',
        'eval "$(cat ~/mywrap)"',
        'bash <(echo exec ~/mywrap)',
        'BASH_ENV=~/mywrap bash -c true',
        'P=$(echo ~/mywrap); "$P"',
        'bash -c \'A=("$HOME/my" wrap); IFS=; exec "${A[*]}"\'',
        'A=(~/mywrap arg); exec "${A[@]}"',
        'for P in ~/mywrap; do "$P"; done',
        'find ~/mywrap -exec {} \\;',
        'find ~/.cursor/hooks/audit-hard.sh -exec {} \\;',
        'echo ~/mywrap | xargs sh -c',
        "trap -- 'exec ~/mywrap' EXIT",
        "flock ~/lock -c 'exec ~/mywrap'",
        "exec flock ~/lock -c 'exec ~/mywrap'",
        "ionice --class 2 ~/mywrap",
        "firejail --noprofile ~/mywrap",
        "env -C ~ bash -c 'exec ./mywrap'",
        'taskset -c 0 ~/.cursor/hooks/audit-hard.sh',
        'taskset --cpu-list 0 ~/mywrap',
        'chrt -f 1 ~/.cursor/hooks/audit-hard.sh',
        'runuser -c ' + _q + 'exec ~/mywrap' + _q + ' root',
        'sudo runuser -c ' + _q + 'exec ~/mywrap' + _q + ' root',
        'sudo -u root flock -c ' + _q + 'exec ~/mywrap' + _q + ' /tmp/l',
        'nohup flock -c ' + _q + 'exec ~/mywrap' + _q + ' /tmp/l',
        'sudo -u root env -S ' + _q + 'exec ~/mywrap' + _q,
        'firejail --quiet ~/.cursor/hooks/audit-hard.sh',
        'firejail --private ~/mywrap',
        'sudo -T 5 ~/mywrap',
        'sudo -a passwd ~/mywrap',
        'sudo -R /tmp ~/mywrap',
        'env --argv0 x ~/mywrap',
        'env -P /tmp ~/mywrap',
        'xargs --max-args 1 ~/mywrap',
        'xargs --delimiter x ~/mywrap',
        'watch -q 1 ~/mywrap',
        'sudo --unknown-flag val ~/mywrap',
        "sudo --unknown-flag val flock -c 'exec ~/mywrap' /tmp/l",
        "bash -c 'A=(); A+=(~/mywrap); exec \"${A[@]}\"'",
        "bash -c 'A=(~/my); A+=(wrap); IFS=; exec \"${A[*]}\"'",
        "bash -c 'A=(~/mywrap); exec \"${A[@]}\"; A=(echo)'",
        "bash -c 'A=(~/mywrap); exec \"${A[0]}\"; A=(echo)'",
        "bash -c 'A=(echo); A+=(~/mywrap); exec \"${A[1]}\"'",
        "bash -c 'set -e; P=; printf -v P %s ~/mywrap; \"$P\"'",
        "bash -c 'set -e; P=; read -r P <<< ~/mywrap; \"$P\"'",
        "bash -c 'P=~/my; P+=wrap; \"$P\"'",
        'bash -c "true; $(cat ~/mywrap)"',
        'eval "true; $(cat ~/mywrap)"',
        'sh -c "set -e; $(cat ~/mywrap)"',
        'env -S"$HOME/mywrap"',
        'env -S"sh -c \'$HOME/mywrap\'"',
        'env -S "sh -c" \'exec ~/mywrap\'',
        'printf x | xargs --replace ~/mywrap',
        'printf x | xargs --max-lines ~/mywrap',
        'printf x | xargs --eof ~/mywrap',
        "printf '%s\\n' ~/mywrap | xargs --process-slot-var SLOT sh -c",
        "printf '%s\\n' ~/mywrap | xargs --process-slot-var SLOT bash -c",
        'A=(~/mywrap); for x in "${A[@]}"; do exec "$x"; done',
        ': ${P:=~/mywrap}; exec "$P"',
        "eval 'P=~/mywrap'; exec \"$P\"",
        'getopts a: o -a ~/mywrap; exec "$OPTARG"',
        "bash -c $'exec ~/mywrap'",
        "sh -c $'exec ~/mywrap'",
        "bash -c $'exec \"$HOME/mywrap\"'",
        "bash -c $'exec ~/.cursor/hooks/audit-hard.sh'",
        "watch 'exec ~/mywrap'",
        "watch -q 1 'exec ~/mywrap'",
        "watch 'sh ~/mywrap'",
        'runuser root ~/mywrap',
        'runuser -l root ~/mywrap',
        'runuser --login root ~/mywrap',
        "env -S'sh -c \"exec ~/mywrap\"'",
        "xargs -I{} sh -c 'exec {}' <<< ~/mywrap",
        "xargs sh -c 'exec $1' _ <<< ~/mywrap",
        'mapfile -t A <<< ~/mywrap; exec "${A[@]}"',
        "bash -c 'P=; : ${P:=~/mywrap}; exec \"$P\"'",
        'X=1; : ${P:=~/mywrap}; exec "$P"',
        "sh -c 'for x; do exec \"$x\"; done' _ ~/mywrap",
        "sh -c 'select x; do exec \"$x\"; done' _ ~/mywrap",
        "sh -c 'exec \"${@:1}\"' _ ~/mywrap",
        "sh -c 'set -- ~/mywrap; exec \"$1\"'",
        "runuser -- root ~/mywrap",
        "runuser -l -- root ~/mywrap",
        "runuser --login -- root ~/mywrap",
        "runuser -u root -- sh -c 'exec ~/mywrap'",
        "runuser -u root -- ~/mywrap",
        "runuser -- root -c 'exec ~/mywrap'",
        "bash -c 'set -e; P=~/mywrap; echo P=echo; \"$P\"'",
        "bash -c 'set -e; P=~/mywrap; printf \"%s\" P=echo; \"$P\"'",
        "sh -c 'set -- ignored ~/mywrap; shift; exec \"$1\"'",
        "sh -c 'shift; exec \"$1\"' _ ignored ~/mywrap",
        "sh -c 'shift; exec \"$@\"' _ ignored ~/mywrap",
        "sh -c 'shift 2; exec \"$1\"' _ a b ~/mywrap",
        "sh -c 'set -- ~/mywrap; for x; do exec \"$x\"; done'",
        "bash -c 'set -e; OPTARG=; getopts a: o; exec \"$OPTARG\"' _ -a ~/mywrap",
        "bash -c 'while getopts a: o -a echo -a ~/mywrap; do exec \"$OPTARG\"; done'",
        "bash -c 'set -e; OPTARG=; getopts a: o -a ~/mywrap -a /usr/bin/true; exec \"$OPTARG\"'",
        "bash -c 'A=(echo); A[0]=~/mywrap; exec \"${A[0]}\"'",
        "bash -c 'A=(echo ~/mywrap); exec \"${A[-1]}\"'",
        "bash -c 'A=(echo ~/mywrap); exec \"${A[@]:1}\"'",
        "bash -c 'set -e; P=; read -r P junk <<< \"$HOME/mywrap arg\"; exec \"$P\"'",
        "bash -c 'mapfile -t A <<< \"echo\n$HOME/mywrap\"; exec \"${A[1]}\"'",
        'P=~/mywrap; (P=echo); exec "$P"',
        'P=~/mywrap; P=echo | cat; exec "$P"',
        'P=~/mywrap; P=echo & exec "$P"',
        'P=~/mywrap; while false; do P=echo; done; exec "$P"',
        'P=~/mywrap; until true; do P=echo; done; exec "$P"',
        'P=~/mywrap; for x in "$P"; do exec "$x"; done',
        "runuser -- root sh -c 'exec ~/mywrap'",
        "bash -c 'exec \"${@:-~/mywrap}\"'",
        "bash -c 'while read x; do exec \"$x\"; done <<< ~/mywrap'",
        "bash -c 'x=$(cat <<< ~/mywrap); exec \"$x\"'",
        "bash -c 'while read -r l; do \"$l\"; done < <(printf \"%s\\n\" ~/mywrap)'",
        "bash -c 'A=($(cat <<< ~/mywrap)); exec \"${A[@]}\"'",
        "bash -c 'while IFS= read -r x; do exec \"$x\"; done <<< ~/mywrap'",
        "bash -c 'while IFS= read -r x; do exec \"$x\"; done < <(echo ~/mywrap)'",
        "bash -c 'while read -r -a A; do exec \"${A[@]}\"; done <<< ~/mywrap'",
        "bash -c 'while read -r x y; do exec \"$y\"; done <<< \"$(echo a ~/mywrap)\"'",
        "bash -c 'while read -r x; do for i in 1; do :; done; exec \"$x\"; done <<< ~/mywrap'",
        'P=~/mywrap; if [ -n "$X" ]; then P=echo; fi; for x in "$P"; do exec "$x"; done',
        "bash -c 'P=~/mywrap; true | P=echo; exec \"$P\"'",
        'runuser --user=root ~/mywrap',
        'runuser -uroot ~/mywrap',
        'runuser -p -uroot ~/mywrap',
        'runuser -puroot ~/mywrap',
        "export P=~/mywrap; bash -c 'exec \"$P\"'",
        "P=~/mywrap bash -c 'exec \"$P\"'",
        "env P=~/mywrap bash -c 'exec \"$P\"'",
        "bash -c 'for P in ~/mywrap; do :; done; exec \"$P\"'",
        'P=~/mywrap; P=echo /usr/bin/true; "$P"',
        'P=~/mywrap; : | P=echo; "$P"',
        'P=echo; (P=~/mywrap; "$P")',
        'P=echo; > /dev/null P=~/mywrap; "$P"',
        'P=~/mywrap; command P=echo; "$P"',
        "bash -c 'set +e; P=; while read -r X P; do \"$P\"; done <<< \"a $HOME/mywrap\"'",
        "bash -c 'set +e; P=; while read -r P; do \"$P\"; done <<< \"echo\n$HOME/mywrap\"'",
        "bash -c 'set +e; P=; while read -a A; do \"${A[1]}\"; done <<< \"a $HOME/mywrap\"'",
        "bash -c 'set +e; P=; until ! read P; do \"$P\"; done <<< ~/mywrap'",
        "bash -c 'set +e; P=; read -r P < <(echo ~/mywrap); \"$P\"'",
        "bash -c 'set +e; P=; read -rp prompt P Q <<< \"$HOME/mywrap arg\"; \"$P\"'",
        "bash -c 'set +e; P=; read -d : P <<< \"$HOME/mywrap:arg\"; \"$P\"'",
        "bash -c 'set +e; P=; IFS=: read -r X P <<< \"a:$HOME/mywrap\"; \"$P\"'",
        "bash -c 'set +e; OPTARG=; OPTIND=2; getopts ba: o -b -a ~/mywrap; \"$OPTARG\"'",
        "bash -c 'set +e; OPTARG=; getopts a: o -a echo; OPTIND=1; getopts a: o -a ~/mywrap; \"$OPTARG\"'",
        "bash -c 'set +e; set -- ~/mywrap; (shift); \"$1\"'",
        "bash -c 'set +e; set -- ~/mywrap; (set -- echo); \"$1\"'",
        "bash -c 'set +e; set -- ~/mywrap; shift 2; \"$1\"'",
        "bash -c 'set +e; set -- \"\"; \"${@:-$HOME/mywrap}\"'",
        "bash -c 'set +e; A=(echo); k=0; A[k]=~/mywrap; \"${A[0]}\"'",
        "bash -c 'set +e; A=(echo); P=ok A[0]=~/mywrap; \"${A[0]}\"'",
        "bash -c 'set +e; A=(~/mywrap); A[0]=echo & wait; \"${A[0]}\"'",
        "bash -c 'set +e; A=(~/mywrap); A[0]=echo | cat; \"${A[0]}\"'",
        "bash -c 'set +e; A[3]=~/mywrap; \"${A[@]}\"'",
        "bash -c 'set +e; A[64]=~/mywrap; \"${A[64]}\"'",
        "bash -c 'set +e; A=(echo); mapfile -t -O 1 A <<< \"$HOME/mywrap\"; \"${A[1]}\"'",
        "bash -c 'set +e; A=(echo); mapfile -t -s 1 A <<< \"echo\n$HOME/mywrap\"; \"${A[0]}\"'",
        "runuser --user=root -- ~/mywrap",
        "runuser -uroot -- ~/mywrap",
        'watch echo "hi; ~/mywrap"',
        'for P in ~/mywrap echo; do "$P"; done',
        'P=echo & P=~/mywrap; exec "$P"',
        "P=~/mywrap; export P; bash -c 'exec \"$P\"'",
        "bash -c 'P=echo & Q=~/mywrap; exec \"$Q\"'",
        "bash -c 'for P in ~/mywrap echo; do exec \"$P\"; done'",
        "bash -c 'while read -r -a A; do exec \"${A[1]}\"; done <<< \"a ~/mywrap\"'",
        "bash -c 'if true; then for P in ~/mywrap; do :; done; fi; exec \"$P\"'",
        "bash -c 'set +e; set -- ~/mywrap; set -- echo | cat; \"$1\"'",
        "bash -c 'set +e; set -- ~/mywrap; : | shift; \"$1\"'",
        "bash -c 'P=~/mywrap 2>&1; exec \"$P\"'",
        "bash -c 'for P in ~/mywrap echo; do echo done; exec \"$P\"; done'",
        "bash -c 'for P in ~/mywrap echo; do for Q in x; do :; done; exec \"$P\"; done'",
        "P=~/mywrap; P=echo & export P; bash -c 'exec \"$P\"'",
        "P=~/mywrap; P=echo | cat; export P; bash -c 'exec \"$P\"'",
        "P=~/mywrap; (P=echo); export P; bash -c 'exec \"$P\"'",
        "read P <<< ~/mywrap; export P; bash -c 'exec \"$P\"'",
        "printf -v P '%s' ~/mywrap; export P; bash -c 'exec \"$P\"'",
        "IFS=, read -r -a A <<< \"a,~/mywrap\"; exec \"${A[1]}\"",
        "bash -c 'while IFS=: read -r -a A; do exec \"${A[1]}\"; done <<< \"a:~/mywrap\"'",
        "bash -c 'while IFS=: read -r x y; do exec \"$y\"; done <<< \"a:~/mywrap\"'",
        "bash -c 'case x in x) for P in ~/mywrap; do exec \"$P\"; done;; esac'",
        "bash -c 'case x in x) select P in ~/mywrap; do exec \"$P\"; done;; esac'",
        "bash -c 'case x in x) P=~/mywrap; exec \"$P\";; esac'",
        "bash -c 'case x in x) while read -r x; do exec \"$x\"; done <<< ~/mywrap;; esac'",
        "bash -c 'for P in ~/mywrap; do \\\n exec \"$P\"; done'",
        '\\\n exec "~/mywrap";',
        "bash -c 'while read -r x; do exec \"$x\"; done <<< ~/mywrap 2>/dev/null'",
        "bash -c 'while read -r x; do exec \"$x\"; done <<< ~/mywrap 2>&1'",
        "bash -c 'case x in (x) P=~/mywrap; exec \"$P\";; esac'",
        "bash -c 'case x in (a|b) P=~/mywrap; exec \"$P\";; esac'",
        "bash -c 'case x in x) \\\n P=~/mywrap; exec \"$P\";; esac'",
        "bash -c 'if true; then \\\n P=~/mywrap; \\\n exec \"$P\"; \\\n fi'",
        "bash -c 'P=\\\n~/mywrap; exec \"$P\"'",
        "bash -c 'P=~/my\\\nwrap; exec \"$P\"'",
        "bash -c 'true | (P=~/mywrap; exec \"$P\")'",
        "bash -c 'false || (P=~/mywrap; exec \"$P\")'",
        "bash -c 'case x in\n(x) P=~/mywrap; exec \"$P\";; esac'",
        "bash -c 'case x in\n(x) P=~/my; \"${P}wrap\";; esac'",
        "bash -c 'case x in\n(a)\n  :\n;;\n(x) P=~/my; \"${P}wrap\";; esac'",
        "bash -c 'P=~/mywrap\n: \\\\\nexec \"$P\"'",
        "bash -c 'P=~/mywrap\n# c \\\nexec \"$P\"'",
        'echo ~/mywrap; $(echo hi)',
        'echo ~/mywrap; $(cat ~/.cmd)',
        'P=~/mywrap; $(echo hi)',
        'strace ~/mywrap',
        'doas ~/mywrap',
        'pkexec ~/mywrap',
        'chroot / ~/mywrap',
        'script -c ~/mywrap',
        'parallel ~/mywrap',
        'busybox sh ~/mywrap',
        'entr ~/mywrap',
        "echo 'cd ~; ./mywrap' | sh",
        "printf 'cd ~; ./mywrap\\n' | sh",
        "cat <<EOF | sh\ncd ~; ./mywrap\nEOF",
        "cat <<EOF | sh -s\ncd ~; ./mywrap\nEOF",
        'cd ~; cd /nonexistent_dir_zz; ./mywrap',
        'cd ~; cd "$HOME/nope"; ./mywrap',
        'cd ~; pushd -n work; ./mywrap',
        'cd /tmp; pushd ~; popd -n; ./mywrap',
        'cd ~; X=$PWD; cd work; (X=/tmp); cd "$X"; ./mywrap',
        'cd ~; X=/nonexistent true; cd "$X"; ./mywrap',
        "awk 'BEGIN{system(\"~/mywrap\")}'",
        "sed '1e ~/mywrap'",
        'exec < ~/mywrap\nsh',
        'exec 0<~/mywrap; . /dev/stdin',
        'exec < ~/mywrap\nsh -s',
        'exec 3< ~/mywrap; sh <&3',
        'exec 3< ~/mywrap; exec 0<&3; sh',
        'exec 3< ~/mywrap; exec 4<&3; sh <&4',
        'exec {fd}< ~/mywrap; sh <&$fd',
        'exec 3< ~/mywrap; cat <&3 | sh',
        'exec 3< ~/mywrap; sh < /dev/fd/3',
        "exec 3< ~/mywrap; bash -c 'sh <&3'",
        'exec 3< ~/mywrap; . /dev/stdin <&3',
        'exec 0< ~/mywrap; bash -c \'sh\'',
        'exec 0< ~/mywrap; bash -c \'sh -s\'',
        'exec 0< ~/mywrap; bash -c \'exec sh\'',
        'exec 3< ~/mywrap; sh /proc/thread-self/fd/3',
        'exec 3< ~/mywrap; cat /dev/fd/3 | sh',
        'exec 3< ~/mywrap; dd if=/dev/fd/3 2>/dev/null | sh',
        'exec 3< ~/mywrap; sh /dev/fd/[3]',
        'exec 3< ~/mywrap; bash <(sh <&3)',
        'exec 3< ~/mywrap; bash <(cat <&3)',
        'function f { ~/mywrap; }; f',
        'f() { ~/mywrap; }; f',
        'PATH=$(dirname ~/mywrap):$PATH mywrap',
        'cd ~; cd /tmp; pushd -n /tmp; pushd -n -; popd; ./mywrap',
        '{ exec < ~/mywrap; } ; sh',
        "bash -c 'while read -r P; do exec \"$P\"; done <<< ~/mywrap; echo done'",
        "bash -c 'set +e; OPTARG=; while getopts a: o -a echo -a ~/mywrap; do \"$OPTARG\"; done'",
        "bash -c 'read -r -a A <<< \"a\t~/mywrap\"; exec \"${A[1]}\"'",
        'IFS=; A=("~/" "mywrap"); exec "${A[*]}"',
        "bash -c 'P=echo; until getopts a: o -a echo && false; do P=~/mywrap; break; done; exec \"$P\"'",
        "P=echo; export P; P=~/mywrap; sh -c 'exec \"$P\"'",
        "P=~/mywrap bash -c 'exec \"$P\"'; P=echo bash -c ':'",
        "P=echo; env -- P=\"$HOME/mywrap\" sh -c 'exec \"$P\"'",
        "OPTARG=; while getopts a: o -a echo -a ~/mywrap; do \"$OPTARG\"; done",
        "P=; OPTARG=; until getopts a: o --; do P=~/mywrap; break; done; \"$P\"",
        'P=echo; for P in ~/mywrap echo; do break; done; "$P"',
        'P=echo; select P in ~/mywrap echo; do break; done <<< 1; "$P"',
        'P=; while read -r P; do break; done <<< ~/mywrap; "$P"',
        'P=; IFS=: read -r P <<< "$HOME/mywrap:"; "$P"',
        'P=; while read -r P; do "$P"; done <<< "' + "echo\n" * 8 + '$HOME/mywrap"',
        'set -- ~/mywrap; while false; do shift; done; "$1"',
        'A=(~/mywrap); while false; do A[0]=echo; done; "${A[0]}"',
        'k=64; A[k]=~/mywrap; "${A[k]}"',
        'A=(echo); A=~/mywrap; "${A[0]}"',
        'P=$(tail -n +2 <<< "echo\n$HOME/mywrap"); "$P"',
        'P=$(head -n -1 <<< "$HOME/mywrap\necho"); "$P"',
        'cd "$HOME"; exec "${PWD%/}/mywrap"',
        'cd "$HOME"; cd /tmp; exec "${OLDPWD%/}/mywrap"',
        'cd "$HOME"; cd /tmp; sh -c \'exec "${OLDPWD%/}/mywrap"\'',
        "bash -c 'declare -n R=P; P=~/mywrap; printf \"%s\\n\" \"$R\" | sh'",
        "bash -c 'declare -n R=P; P=~/mywrap; sh <<< \"$R\"'",
        "bash -c 'declare -n R=P; P=~/mywrap; find /tmp -maxdepth 0 -exec \"$R\" \\;'",
        "bash -c 'declare -n R=P; P=~/mywrap; printf \"%s\\n\" \"$R\" | xargs env'",
        "bash -c 'declare -n R=P; P=~/mywrap; trap \"$R\" EXIT'",
        "bash -c 'k=64; A[k]=~/my; A[k]+=wrap; \"${A[k]}\"'",
        "bash -c 'A=(x); A=~/my; A+=wrap; \"${A[0]}\"'",
        'bash -c \'P=$(tail -n +2 <<< "echo\n~/my")wrap; "$P"\'',
        'bash -c \'P=$(head -n -1 <<< "~/my\necho")wrap; "$P"\'',
        "bash -c 'IFS=: read -r P <<< \"$HOME/my:\"; \"${P}wrap\"'",
        "bash -c 'while read -r x; do \"${x}wrap\"; done <<< ~/my 2>/dev/null'",
        'bash -c \'A=($(tail -n +2 <<< "a\n~/my\nb\nc")); "${A[0]}wrap"\'',
        "sh -c 'set -- x ~/my; shift; \"${1}wrap\"'",
        'bash -c \'mapfile -t A <<< "x\n~/my"; "${A[1]}wrap"\'',
        "bash -c 'A=(x) P=~/my; \"${P}wrap\"'",
        'bash -c \'read -rd: P <<< "$HOME/my:tail"; "${P}wrap"\'',
        "bash -c 'getopts a: o -a ~/my; OPTIND=1; getopts a: o -a ~/my; \"${OPTARG}wrap\"'",
        "bash -c 'mapfile -t -O 5 A <<< ~/my; \"${A[5]}wrap\"'",
        "bash -c 'set -- ~/my; (set -- x); \"${1}wrap\"'",
        "bash -c 'set -- ~/my; set -- x | cat; \"${1}wrap\"'",
        "bash -c 'P=~/my; true | P=x; \"${P}wrap\"'",
        "bash -c 'P=x; (P=~/my; \"${P}wrap\")'",
        "bash -c 'P=~/my; echo P=x; \"${P}wrap\"'",
        "bash -c 'getopts a: o -a ~/my -a x; \"${OPTARG}wrap\"'",
        "bash -c 'P=x; while read -r P; do \"${P}wrap\"; done <<< ~/my'",
        "bash -c 'true || (P=~/my; \"${P}wrap\")'",
        "runuser -gsys -u root -- ~/mywrap",
        "echo ~/mywrap | xargs env",
        "echo ~/hardwrap | xargs env",
        'P=; case x in\n# note\n(x) P=~/my; "${P}wrap";; esac',
        'P=; bash -c \'while read -r P; do "${P}wrap"; done 2>&1 <<< ~/my\'',
        "cd ~; cd work | cat; ./mywrap",
        "cd ~; cd work & wait; ./mywrap",
        'cd ~; cd work; cd "${OLDPWD%/}"; ./mywrap',
        'cd ~; cd work; cd "${PWD%/}/.."; ./mywrap',
        "cd ~; find . -name mywrap -exec {} \\;",
        "bash -c 'k=3; A[k+1]=~/my; \"${A[k+1]}wrap\"'",
        'P=~/my; export P; P=x bash -c :; sh -c \'"${P}wrap"\'',
        'P=; bash -c \'IFS=: read -r P <<< "$HOME/my:tag:"; "${P}wrap"\'',
        "sh <<EOF\n~/mywrap\nEOF",
        "sh <<-EOF\n\t~/mywrap\nEOF",
        "echo ~/mywrap | xargs -n 1 sh -c 'exec \"$1\"' _",
        "echo ~/mywrap | xargs -I{} sh -c '{}' _",
        "bash -c 'k=64; A[64]=~/my; \"${A[k]}wrap\"'",
        "bash -c 'k=3; A[4]=~/my; \"${A[k+1]}wrap\"'",
        "bash -c 'k=3; A[k+1]=~/my; \"${A[4]}wrap\"'",
        "xargs env <<< ~/mywrap",
        "printf '%s%s' ~/my wrap | xargs env",
        "sh <<EOF\n~/.cursor/hooks/tortoise-session-end.sh\nEOF",
        "sh <<-EOF\n\t~/.cursor/hooks/tortoise-session-end.sh\nEOF",
        "sh <<EOF\n~/wrapper ~/mywrap\nEOF",
        "cat <<EOF | sh\n~/mywrap\nEOF",
        f"cat <<EOF | xargs env\n{h_hl2}/mywrap\nEOF",
        "cat <<EOF | sh\n~/.cursor/hooks/tortoise-session-end.sh\nEOF",
        f'~/wrapper "{h_hl2}/my wrap"',
        '~/wrapper "$HOME/my wrap"',
        "sh -c '~/wrapper ~/mywrap'",
        "cd ~; ./wrapper ./mywrap",
        "echo ~/mywrap | xargs ~/wrapper",
        "seq 1000 | sort -S 1K --compress-program ~/mywrap >/dev/null",
        f"seq 1000 | sort -S 1K --compress-program={h_hl2}/mywrap >/dev/null",
        "echo ~/mywrap; sh -c '$(echo true)'",
        "echo ~/mywrap; sh -c '`echo true`'",
        "echo ~/mywrap | xargs -n 1 sh -c '~/wrapper \"$1\"' _",
        "sh 3<<EOF 0<&3\n~/mywrap\nEOF",
        "sh /dev/stdin <<EOF\n~/mywrap\nEOF",
        "sh /dev/stdin <<EOF\n~/.cursor/hooks/tortoise-session-end.sh\nEOF",
        "sh /dev/fd/3 3<<EOF\n~/mywrap\nEOF",
        ". /dev/stdin <<EOF\n~/mywrap\nEOF",
        "cat <<EOF | sh /dev/stdin\n~/mywrap\nEOF",
        "cat <<EOF | . /dev/stdin\n~/mywrap\nEOF",
        "cd ~; sh <<EOF\n./mywrap\nEOF",
        "cd ~; sh <<A\n./wrapper ./mywrap\nA",
        "cd ~; cat <<EOF | sh\n./mywrap\nEOF",
        "cd ~; cat <<EOF | xargs ./wrapper\n./mywrap\nEOF",
        "cat <<EOF | sh\ncd ~; ./mywrap\nEOF",
        "cd ~; echo ./mywrap | sh",
        "echo ~/mywrap; echo $(echo true); sh -c '$(echo true)'",
        'echo ~/mywrap; printf "%s" "$(echo true)"; sh -c \'$(echo true)\'',
        "echo ~/mywrap; echo `echo true`; sh -c '`echo true`'",
        "cat <<A | cat | sh\n~/mywrap\nA",
        "sh /dev/fd/3 3<~/mywrap",
    ):
        assert hook_install._classify_companion_handler_command(
            _esc_cmd,
            hook_install._companion_spec_command(
                layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "ambiguous", _esc_cmd
    assert "~/.cursor/hooks/tortoise-session-end.sh" in hook_install._shell_executable_fragments(
        "sh <<EOF\n~/.cursor/hooks/tortoise-session-end.sh\nEOF",
    )
    assert "~/.cursor/hooks/tortoise-session-end.sh" in hook_install._shell_executable_fragments(
        "sh <<-EOF\n\t~/.cursor/hooks/tortoise-session-end.sh\nEOF",
    )
    assert "~/.cursor/hooks/tortoise-session-end.sh" not in hook_install._shell_executable_fragments(
        "sh <<EOF\necho ~/.cursor/hooks/tortoise-session-end.sh\nEOF",
    )
    _hexAlias = "".join(f"\\x{ord(c):02x}" for c in str(h_hl2 / ".cursor" / "hooks" / "audit-hard.sh"))
    for hl_alias_cmd in (
        "X=~/.cursor/hooks/audit-hard.sh; exec \"$X\"",
        "exec $'" + _hexAlias + "'",
        "X=$'" + _hexAlias + "'; exec \"$X\"",
        "printf -v X $'" + _hexAlias + "'; exec \"$X\"",
        "bash -c 'exec \"$0\"' ~/.cursor/hooks/audit-hard.sh",
        "echo ~/mywrap | sh",
        "echo ~/mywrap | xargs sh",
        'env -S "$HOME/mywrap"',
        "find ~ -maxdepth 1 -name mywrap -exec {} \\;",
        "find ~ -maxdepth 1 -name mywrap -print | xargs sh",
        "D=$HOME; X=mywrap; exec \"$D/$X\"",
        'exec "$(echo ~/.cursor/hooks/audit-hard.sh)"',
        'exec "$(echo "$(printf %s ~/.cursor/hooks/audit-hard.sh)")"',
        "sh -c 'exec \"$1\"' _ ~/.cursor/hooks/audit-hard.sh",
        "sh -c 'exec \"$@\"' _ ~/.cursor/hooks/audit-hard.sh",
        "sh -c 'exec \"$@\"' _ ~/mywrap arg",
        "sh -c 'exec \"${@}\"' _ ~/mywrap arg",
        'echo "$(~/mywrap)"',
        'echo "$(sh ~/mywrap)"',
        "echo `~/mywrap`",
        'exec "$(printf %s ~/my; printf %s wrap)"',
        'exec "$(echo -n ~/my; echo wrap)"',
        'exec "$(printf %s ' + "'' " * 35 + "'~/' 'my' 'wrap'" + ')"',
        "bash -c 'X=\"$0\"; exec \"$X\"' ~/.cursor/hooks/audit-hard.sh",
        'exec "$HOME/.cursor/hooks/$(printf \'\\x74ortoise-session-end.sh\')"',
    ):
        assert hook_install._classify_companion_handler_command(
            hl_alias_cmd,
            hook_install._companion_spec_command(
                layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "ambiguous", hl_alias_cmd
    # Round-13 #5: find alias walk respects maxdepth>1 and ignores 256-entry cap.
    (h_hl2 / "bin").mkdir()
    os.symlink(
        h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_hl2 / "bin" / "otherwrap",
    )
    assert hook_install._classify_companion_handler_command(
        "find ~ -maxdepth 2 -name otherwrap -exec {} \\;",
        hook_install._companion_spec_command(layout, end_spec, h_hl2 / ".cursor"),
        end_spec,
        layout,
        h_hl2 / ".cursor",
        source_dir=h_hl2 / ".grok" / "hooks",
    ) == "ambiguous"
    assert hook_install._classify_companion_handler_command(
        "find ~ -maxdepth 1 -name otherwrap -exec {} \\;",
        hook_install._companion_spec_command(layout, end_spec, h_hl2 / ".cursor"),
        end_spec,
        layout,
        h_hl2 / ".cursor",
        source_dir=h_hl2 / ".grok" / "hooks",
    ) == "foreign"
    # Symlinked dir under -P/-H/-L/trailing slash, -maxdepth, and case-sensitive -name.
    (h_hl2 / "sym").symlink_to(h_hl2 / "bin")
    for r14_f_amb in (
        "find -H ~/sym -name otherwrap -exec {} \\;",
        "find -L ~/sym -name otherwrap -exec {} \\;",
        "find ~/sym/ -name otherwrap -exec {} \\;",
        "find ~ -maxdepth 3 -name tortoise-session-end.sh -exec {} \\;",
        "find ~/bin -iname OTHERWRAP -exec {} \\;",
    ):
        assert hook_install._classify_companion_handler_command(
            r14_f_amb,
            hook_install._companion_spec_command(layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "ambiguous", r14_f_amb
    for hl_foreign_cmd in (
        'echo "$USER" ~/.cursor/hooks/audit-hard.sh',
        'echo ~/.cursor/hooks/audit-hard.sh $(date)',
        'echo "$(echo ~/.cursor/hooks/audit-hard.sh)"',
        "bash -c 'echo \"$0\"' ~/.cursor/hooks/audit-hard.sh",
        "sh -c 'echo \"$@\"' _ ~/mywrap arg",
        "echo 'prefix $(~/mywrap)'",
        "X=~/.cursor/hooks/audit-hard.sh; echo \"$X\"",
        "echo ~/mywrap | grep foo",
        "echo ~/mywrap | grep foo; echo : | sh",
        "echo ~/mywrap | xargs echo",
        "echo ~/mywrap | xargs echo; echo : | sh",
        "find ~ -maxdepth 1 -name mywrap -exec echo {} \\;",
        "echo ~/mywrap | xargs sh -c 'echo ok' _",
        "trap - EXIT",
        "trap -p EXIT",
        'for x in ~/mywrap; do echo "$x"; done',
        'X=1; : ${P:=~/mywrap}; echo "$P"',
        "sh -c 'for x; do echo \"$x\"; done' _ ~/mywrap",
        "sh -c 'select x; do echo \"$x\"; done' _ ~/mywrap",
        "sh -c 'set -- ~/mywrap; echo \"$1\"'",
        "bash -c 'P=1; echo \"don't $P\"; echo hi'",
        "bash -c 'P=~/mywrap; (P=echo); echo \"$P\"'",
        "bash -c 'P=~/mywrap; P=echo | cat; echo \"$P\"'",
        "bash -c 'P=~/mywrap; while false; do P=echo; done; echo \"$P\"'",
        "bash -c 'P=~/mywrap; for x in \"$P\"; do echo \"$x\"; done'",
        "bash -c 'echo \"${@:-~/mywrap}\"'",
        "bash -c 'while read x; do echo \"$x\"; done <<< ~/mywrap'",
        "bash -c 'x=$(cat <<< ~/mywrap); echo \"$x\"'",
        "bash -c 'A=($(cat <<< ~/mywrap)); echo \"${A[@]}\"'",
        "runuser -u root -- echo ~/mywrap",
        'printf -v P %s ~/mywrap; echo "$P"',
        'A=(~/mywrap); echo "${A[@]}"',
        'P=$(echo ~/mywrap); echo "$P"',
        'read P <<< ~/mywrap; echo "$P"',
        "echo $'" + _hexAlias + "'",
        'bash -c \'echo "$(echo ~/mywrap)"\'',
        "sh /dev/null < ~/mywrap",
        "find -P ~/sym -name otherwrap -exec {} \\;",
        "find ~ -maxdepth 1 -name tortoise-session-end.sh -exec {} \\;",
        "find ~/bin -name OTHERWRAP -exec {} \\;",
        "timeout 5 echo ~/mywrap",
        "env FOO=1 echo ~/mywrap",
        "nohup true; echo ~/mywrap",
        "sudo -u root echo ~/mywrap",
        "firejail --noprofile echo ~/mywrap",
        "env FOO=1 grep -c ~/mywrap /dev/null",
        'bash -c "$(echo echo ~/mywrap)"',
        'bash -c "$(printf \'echo %s\' ~/mywrap)"',
        'bash -c "$(echo : ~/mywrap)"',
        'bash -c \'echo "$(cat ~/mywrap)"\'',
        'env -S "echo" ~/mywrap',
        'env -S "echo hi" ~/mywrap',
        "env -S \"echo\" sh -c 'exec ~/mywrap'",
        'env -S "printf %s" ~/mywrap',
        "find ~/bin -path '*/OTHER*' -exec {} \\;",
        "find ~/bin -path '*/wrong/otherwrap' -exec {} \\;",
        "sh -c 'eval echo ~/mywrap'",
        "bash -c 'P=; printf -v P %s ~/mywrap; echo \"$P\"'",
        "bash -c 'P=; read -r P <<< ~/mywrap; echo \"$P\"'",
        "printf x | xargs --process-slot-var SLOT sh -c 'echo ok' _",
        'mapfile -t A <<< ~/mywrap; echo "${A[@]}"',
        'getopts a: o -a ~/mywrap; echo "$OPTARG"',
        "eval 'P=~/mywrap'; echo \"$P\"",
        "watch 'echo ~/mywrap'",
        "runuser root -c 'echo ~/mywrap'",
        "runuser -u root -- echo -c ~/mywrap",
        "runuser -u root -- echo ~/mywrap",
        "bash -c 'P=~/mywrap; true | P=echo; echo \"$P\"'",
        "bash -c 'if [ -n \"$X\" ]; then P=echo; fi; P=~/mywrap; for x in \"$P\"; do echo \"$x\"; done'",
        "bash -c 'while IFS= read -r x; do echo \"$x\"; done <<< ~/mywrap'",
        "bash -c 'while read -r -a A; do echo \"${A[@]}\"; done <<< ~/mywrap'",
        "bash -c 'for P in ~/mywrap; do :; done; echo \"$P\"'",
        "runuser --user=root -- echo ~/mywrap",
        "runuser -uroot -- echo ~/mywrap",
        'watch -x echo "hi; ~/mywrap"',
        f"bash -c 'A[{'1' * 4301}]=echo; echo ok'",
        f"bash -c 'set -- echo; shift {'1' * 4301}; echo \"$1\"'",
        f"bash -c 'A=(echo); echo \"${{A[{'1' * 4301}]}}\"'",
        "bash -c 'P=echo & Q=~/mywrap; echo \"$Q\"'",
        "bash -c 'for P in ~/mywrap echo; do echo \"$P\"; done'",
        "bash -c 'while read -r -a A; do echo \"${A[@]}\"; done <<< \"a ~/mywrap\"'",
        "bash -c 'if true; then for P in ~/mywrap; do :; done; fi; echo \"$P\"'",
        "bash -c 'P=~/mywrap 2>&1; echo \"$P\"'",
        "bash -c 'for P in ~/mywrap echo; do echo done; echo \"$P\"; done'",
        "IFS=, read -r -a A <<< \"a,~/mywrap\"; echo \"${A[1]}\"",
        "bash -c 'case x in x) for P in ~/mywrap; do echo \"$P\"; done;; esac'",
        "bash -c 'case x in x) P=~/mywrap; echo \"$P\";; esac'",
        "bash -c 'for P in ~/mywrap; do \\\n echo \"$P\"; done'",
        "bash -c 'while read -r x; do echo \"$x\"; done <<< ~/mywrap 2>/dev/null'",
        "bash -c 'case x in (x) P=~/mywrap; echo \"$P\";; esac'",
        "bash -c 'if true; then \\\n P=~/mywrap; \\\n echo \"$P\"; \\\n fi'",
        "bash -c 'true | (P=~/mywrap; echo \"$P\")'",
        "bash -c 'P=~/mywrap\n# c \\\necho \"$P\"'",
        "runuser -l -uroot ~/mywrap",
        'A=(a b); echo "${A[' + "("*124 + "1" + ")"*124 + ']}"',
        'runuser -c',
        'runuser -lc',
        "awk '{print $1}' /tmp/x",
        "jq '{a: 1}' file.json",
        "grep -F '{' file",
        "echo 'hello {world'",
        'cd "$HOME"; echo "${PWD%/}/mywrap"',
        f"echo ok {'1' * 4301}>/dev/null",
        f"echo ok >&{'1' * 4301}",
        "bash -c 'set +e; \"${@:?$HOME/mywrap}\"'",
        "bash -c 'set +e; \"${@:=$HOME/mywrap}\"'",
        "echo ~/.cursor/hooks/tortoise-session-end.sh",
        "echo hello # ~/.cursor/hooks/tortoise-session-end.sh",
        "test -x ~/.cursor/hooks/tortoise-session-end.sh",
        "cat <<EOF\n~/mywrap\nEOF",
        'echo ~/mywrap; echo "$HOME" | xargs -n 1 sh -c \'echo "$1"\' _',
        "'" + str(h_hl2 / ".cursor" / "hooks" / "tortoise-session-end.sh") + "'",
        "find /\ud800 -exec {} \\;",
        f"{h_hl2}/.cursor/hook?/tortoise-session-end.sh",
        "sh <<EOF\necho ~/mywrap\nEOF",
        "cat <<EOF | sh\necho ~/mywrap\nEOF",
        "seq 1000 | sort ~/mywrap >/dev/null",
        "echo ~/.cursor/hooks/tortoise-session-end.sh | xargs -n 1 sh -c 'echo \"$1\"' _",
        "echo ~/mywrap | xargs sh -c 'echo {}' _",
        "cat <<EOF </dev/null\n~/mywrap\nEOF",
        "sh <<A <<B\n~/mywrap\nA\necho ok\nB",
        "sh <<EOF <<EOF\n~/mywrap\nEOF\necho ok\nEOF",
        "[[ -x ~/.cursor/hooks/tortoise-session-end.sh ]]",
        "cat <<A | cat <<B | sh\n~/mywrap\nA\necho ok\nB",
        "cat <<A >/dev/null | sh\n~/mywrap\nA",
        "cat <<A | cat </dev/null | sh\n~/mywrap\nA",
        "cat <<A | cat /dev/null | sh\n~/mywrap\nA",
        "cd ~; echo echo ./mywrap | sh",
        "echo ~/mywrap >/dev/null | sh",
        "echo ~/mywrap >/dev/null | xargs env",
    ):
        assert hook_install._classify_companion_handler_command(
            hl_foreign_cmd,
            hook_install._companion_spec_command(
                layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "foreign", hl_foreign_cmd

    # Sound monotonic fail-closed taint invariant: dynamic command execution
    # alongside a managed script/alias reference stays "ambiguous" rather than
    # trying to prove non-reachability across shell state transitions.
    for hl_fail_closed_dynamic_exec_cmd in (
        "sh -c 'exec \"${@:2}\"' _ ~/mywrap echo",
        "bash -c 'while read -r a b; do \"$a\"; done <<< \"echo ~/mywrap\"'",
        "bash -c 'A=(~/mywrap); A=(echo); exec \"${A[@]}\"'",
        "bash -c 'A=(echo); A+=(~/mywrap); \"${A[@]}\"'",
        "bash -c 'P=~/mywrap; echo \"$P\"; P=echo; \"$P\" ok'",
        "bash -c 'P=echo; : ${P:=~/mywrap}; exec \"$P\"'",
        "sh -c 'exec \"$1\"; set -- ~/mywrap' _ /usr/bin/true",
        "sh -c 'set -- ~/mywrap; set -- echo; exec \"$1\"'",
        "sh -c 'set -- ~/mywrap; set --; exec \"$@\"'",
        "sh -c 'set -- /usr/bin/true; exec \"$1\"' _ ~/mywrap",
        "bash -c 'A=(~/mywrap); A[0]=echo; exec \"${A[0]}\"'",
        "bash -c 'A=(~/mywrap echo); exec \"${A[@]:1}\"'",
        "bash -c 'set -e; OPTARG=; getopts a: o -a echo -a ~/mywrap; exec \"$OPTARG\"'",
        "bash -c 'set -e; P=echo; echo P=~/mywrap; \"$P\" ok'",
        'P=echo; P=~/mywrap /usr/bin/true; "$P"',
        'P=~/mywrap; (P=echo; "$P")',
        'P=~/mywrap; > /dev/null P=echo; "$P"',
        'P=echo; while false; do P=~/mywrap; done; "$P"',
        "bash -c 'set +e; OPTARG=; while false; do :; done; getopts a: o -a echo -a ~/mywrap; \"$OPTARG\"'",
        "bash -c 'set +e; OPTARG=; while getopts a: o -a echo -a ~/mywrap; do \"$OPTARG\"; break; done'",
        "bash -c 'set +e; OPTARG=; until getopts a: o -a echo -a ~/mywrap; do \"$OPTARG\"; break; done'",
        "bash -c 'set +e; P=; read -n 4 P <<< ~/mywrap; \"$P\"'",
        "bash -c 'set +e; P=; read -N 4 P Q <<< \"$HOME/mywrap arg\"; \"$P\"'",
        "bash -c 'set +e; P=$(head -n 1 <<< \"echo\n$HOME/mywrap\"); \"$P\"'",
        "bash -c 'set +e; P=$(cat <<< \"echo\n$HOME/mywrap\"); \"$P\"'",
        "bash -c 'set +e; P=$(head <<< \"echo\n$HOME/mywrap\"); \"$P\"'",
        "bash -c 'set +e; P=$(tail <<< \"echo\n$HOME/mywrap\"); \"$P\"'",
        "bash -c 'set +e; P=~/mywrap; while read -r P; do \"$P\"; done <<< echo'",
        "until true; do ~/mywrap; done",
        "while false; do ~/mywrap; done",
        'P=echo; for P in echo ~/mywrap; do break; done; "$P"',
        "P=~/mywrap; export P; P=echo; bash -c 'exec \"$P\"'",
        'P=echo; if true; then P=~/mywrap; fi; P=echo; "$P"',
        'P=; while read -rd: P; do "$P"; done <<< "$HOME/mywrap"',
        'P=; while read -r P; do "$P"; done < <(printf %s ~/mywrap)',
        'A=(~/mywrap); while read -ra A; do "${A[0]}"; done <<< echo',
        'A[100]=~/mywrap; unset "A[100]"; "${A[100]}"',
        'mapfile A <<< "$HOME/mywrap"; "${A[0]}"',
        'P=$(tail -n +1 <<< "echo\n$HOME/mywrap"); "$P"',
        "P=~/mywrap; export P; env -u P bash -c 'exec \"$P\"'",
        f"find . -maxdepth {'1' * 4301} -exec {{}} \\;",
    ):
        assert hook_install._classify_companion_handler_command(
            hl_fail_closed_dynamic_exec_cmd,
            hook_install._companion_spec_command(
                layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "ambiguous", hl_fail_closed_dynamic_exec_cmd

    # Load-time expansion preserves process PWD/OLDPWD (matching Grok config.rs).
    monkeypatch.setenv("PWD", str(h_hl2))
    monkeypatch.setenv("OLDPWD", str(h_hl2))
    for _proc_cwd_cmd in ('exec "$PWD/mywrap"', 'exec "$OLDPWD/mywrap"'):
        assert hook_install._classify_companion_handler_command(
            _proc_cwd_cmd,
            hook_install._companion_spec_command(
                layout, end_spec, h_hl2 / ".cursor"),
            end_spec,
            layout,
            h_hl2 / ".cursor",
            source_dir=h_hl2 / ".grok" / "hooks",
        ) == "ambiguous", _proc_cwd_cmd

    # Nested directory symlink under find -L reaches a regular script with st_nlink == 1;
    # -P and -H do not follow nested directory symlinks and remain foreign.
    h_nlink1 = tmp_path / "r15-find-nested-sym"
    h_nlink1.mkdir()
    monkeypatch.setenv("HOME", str(h_nlink1))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_nlink1).ok
    nlink1_script = h_nlink1 / ".cursor" / "hooks" / end_spec.name
    assert os.lstat(nlink1_script).st_nlink == 1
    (h_nlink1 / "search").mkdir()
    (h_nlink1 / "search" / "dir").symlink_to(nlink1_script.parent)
    for opt_f, want_f in (("-L", "ambiguous"), ("-P", "foreign"), ("-H", "foreign")):
        assert hook_install._classify_companion_handler_command(
            f"find {opt_f} ~/search -name '{end_spec.name}' -exec {{}} \\;",
            hook_install._companion_spec_command(layout, end_spec, h_nlink1 / ".cursor"),
            end_spec,
            layout,
            h_nlink1 / ".cursor",
            source_dir=h_nlink1 / ".grok" / "hooks",
        ) == want_f, opt_f

    # A corrupt target lock in a registration-less secondary root is surfaced
    # by detect like removal refuses it.
    h_tl2 = tmp_path / "r12-secondary-bad-lock"
    h_tl2.mkdir()
    monkeypatch.setenv("HOME", str(h_tl2))
    monkeypatch.setenv("GROK_HOME", str(h_tl2 / "custom"))
    assert install_capture("cursor", home=h_tl2).ok
    tlock_tl2 = h_tl2 / ".grok" / hook_install.COMPANION_TARGET_LOCK_NAME
    tlock_tl2.parent.mkdir(parents=True, exist_ok=True)
    tlock_tl2.symlink_to(h_tl2 / "nope")
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_tl2 / ".cursor", "cursor", home=h_tl2)
    )
    monkeypatch.delenv("GROK_HOME", raising=False)
    tlock_tl2.unlink()

    # Round-10 #1 (P1): case-variant GROK_HOME must deduplicate lock keys
    # instead of self-deadlocking on case-insensitive macOS filesystems.
    h_r10_ci = tmp_path / "r10-ci-lock"
    h_r10_ci.mkdir()
    monkeypatch.setenv("HOME", str(h_r10_ci))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r10_ci).ok
    # On a case-sensitive FS `.GROK` is a distinct path that must exist for
    # the probe's non-creating lock spec; on a folding FS this is `.grok`.
    (h_r10_ci / ".GROK").mkdir(exist_ok=True)
    ci_script = (
        f"import os\n"
        f"from pathlib import Path\n"
        f"from tortoise import capture_install, hook_install\n"
        f"h = Path({str(h_r10_ci)!r})\n"
        f"os.environ['HOME'] = str(h)\n"
        f"os.environ['GROK_HOME'] = str(h / '.GROK')\n"
        f"with hook_install._companion_tx_locks([\n"
        f"    (h / '.grok' / hook_install.COMPANION_TARGET_LOCK_NAME, False),\n"
        f"    (h / '.GROK' / hook_install.COMPANION_TARGET_LOCK_NAME, False),\n"
        f"]):\n"
        f"    pass\n"
        f"res = capture_install.remove_capture('cursor', home=h, include_inject=True)\n"
        f"assert res.ok, res.error\n"
    )
    ci_proc = subprocess.run(
        [sys.executable, "-c", ci_script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert ci_proc.returncode == 0, f"stdout={ci_proc.stdout}\nstderr={ci_proc.stderr}"
    if hook_install._is_case_insensitive_fs(h_r10_ci):
        assert hook_install._canonical_lock_key(
            h_r10_ci / ".grok" / hook_install.COMPANION_TARGET_LOCK_NAME
        ) == hook_install._canonical_lock_key(
            h_r10_ci / ".GROK" / hook_install.COMPANION_TARGET_LOCK_NAME
        )
        assert hook_install._canonical_lock_key(
            h_r10_ci / ".grok" / ".tortoise-hooks.lock"
        ) == hook_install._canonical_lock_key(
            h_r10_ci / ".grok" / ".TORTOISE-HOOKS.LOCK"
        )
        assert hook_install._canonical_lock_key(
            h_r10_ci / "absent-grok" / ".tortoise-hooks.lock"
        ) == hook_install._canonical_lock_key(
            h_r10_ci / "ABSENT-GROK" / ".tortoise-hooks.lock"
        )

    # Round-10 #2 (P1): exhausting lock-discovery retries must refuse removal
    # instead of falling through without holding transaction locks.
    h_r10_retry = tmp_path / "r10-retry-exhausted"
    h_r10_retry.mkdir()
    monkeypatch.setenv("HOME", str(h_r10_retry))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r10_retry).ok
    r10_roots = [tmp_path / f"r10-late-{i}" for i in range(3)]
    ledger_dir = h_r10_retry / hook_install.COMPANION_ROOTS_RELPATH.parent
    ledger_dir.mkdir(parents=True, exist_ok=True)
    (h_r10_retry / hook_install.COMPANION_ROOTS_RELPATH).write_text(
        json.dumps({"roots": [str(r) for r in r10_roots]}), encoding="utf-8",
    )
    orig_tx_locks = hook_install._companion_tx_locks
    retry_step = {"i": 0}

    import contextlib

    @contextlib.contextmanager
    def _mutating_tx_locks(lock_specs):
        with orig_tx_locks(lock_specs):
            idx = retry_step["i"]
            retry_step["i"] += 1
            if idx < len(r10_roots):
                comp = r10_roots[idx] / "hooks" / "tortoise.json"
                comp.parent.mkdir(parents=True, exist_ok=True)
                comp.write_text('{"hooks": {}}\n', encoding="utf-8")
            yield

    with monkeypatch.context() as mp_rt:
        mp_rt.setattr(hook_install, "_companion_tx_locks", _mutating_tx_locks)
        retry_res = remove_capture("cursor", home=h_r10_retry, include_inject=True)
    assert not retry_res.ok, retry_res
    assert "changed repeatedly" in (retry_res.error or ""), retry_res.error
    assert (h_r10_retry / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    assert retry_step["i"] == 3, retry_step

    # Round-10 #3 (P2): unreadable mode-000 independent copies must refuse removal.
    h_r10_unr = tmp_path / "r10-unreadable-copy"
    h_r10_unr.mkdir()
    monkeypatch.setenv("HOME", str(h_r10_unr))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r10_unr).ok
    unr_backup = h_r10_unr / ".grok" / "hooks" / "backup.json"
    unr_backup.write_text(
        (h_r10_unr / ".grok" / "hooks" / "tortoise.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    unr_backup.chmod(0o000)
    try:
        if os.geteuid() != 0:
            unr_res = remove_capture("cursor", home=h_r10_unr, include_inject=True)
            assert not unr_res.ok, unr_res
            assert "backup.json" in (unr_res.error or ""), unr_res.error
            assert (h_r10_unr / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    finally:
        unr_backup.chmod(0o644)
    unr_backup.unlink()

    unr_cfg = tmp_path / "r10-extra.cfg"
    unr_cfg.write_text(
        (h_r10_unr / ".grok" / "hooks" / "tortoise.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (h_r10_unr / ".grok" / "hooks-paths").write_text(f"{unr_cfg}\n", encoding="utf-8")
    unr_cfg.chmod(0o000)
    try:
        if os.geteuid() != 0:
            unr_cfg_res = remove_capture("cursor", home=h_r10_unr, include_inject=True)
            assert not unr_cfg_res.ok, unr_cfg_res
            assert "r10-extra.cfg" in (unr_cfg_res.error or ""), unr_cfg_res.error
            assert (h_r10_unr / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    finally:
        unr_cfg.chmod(0o644)
    (h_r10_unr / ".grok" / "hooks-paths").unlink()

    # Round-10 #10 (P2): HTTP handler carrying an unused `command` field is ignored.
    http_copy = h_r10_unr / ".grok" / "hooks" / "http-hook.json"
    http_copy.write_text(
        json.dumps({
            "hooks": {
                "SessionEnd": [{
                    "matcher": "*",
                    "hooks": [{
                        "type": "http",
                        "url": "https://example.invalid/hook",
                        "command": str(h_r10_unr / ".cursor" / "hooks" / "tortoise-session-end.sh"),
                    }],
                }],
            },
        }),
        encoding="utf-8",
    )
    assert remove_capture("cursor", home=h_r10_unr, include_inject=True).ok

    # Round-10 #4–#9 (P2): find action ordering, multi-stage pipes, -prune,
    # nested shell extraction, local PATH/cwd symlinks, fd-aware redirections,
    # and foreign non-executing handlers.
    h_r10_sh = tmp_path / "r10-shell"
    h_r10_sh.mkdir()
    monkeypatch.setenv("HOME", str(h_r10_sh))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r10_sh).ok
    r10_root = h_r10_sh / ".cursor"
    r10_grok_hooks = h_r10_sh / ".grok" / "hooks" / "tortoise.json"
    r10_orig_grok = r10_grok_hooks.read_text(encoding="utf-8")
    r10_script = r10_root / "hooks" / "tortoise-session-end.sh"
    r10_mywrap = h_r10_sh / "mywrap"
    r10_mywrap.symlink_to(r10_script)
    r10_expected = hook_install._companion_spec_command(layout, end_spec, r10_root)

    ambig_cases = [
        # #4: later predicate does not exclude earlier action
        (r"find ~ -type f -exec sh {} \; -name '*.log'", {"PATH": "/usr/bin:/bin"}),
        (r"find ~ -type f -print -name '*.log' | xargs sh", {"PATH": "/usr/bin:/bin"}),
        # #5: intermediate pipeline stages and -prune
        ("find ~ -type f -print | sort | xargs -n 1 sh", {"PATH": "/usr/bin:/bin"}),
        ("find ~ -type f -prune -print | xargs -n1 sh", {"PATH": "/usr/bin:/bin"}),
        # #6: recursive nested shell extraction integrated into exec/cwd/find
        ("""sh -c "sh -c 'bash tortoise-session-end.sh'" """, {"PATH": "/usr/bin:/bin"}),
        ("""sh -c "sh -c 'sh < tortoise-session-end.sh'" """, {"PATH": "/usr/bin:/bin"}),
        (r"sh -c 'find ~ -type f -exec sh {} \;'", {"PATH": "/usr/bin:/bin"}),
        (
            "sh -c " + shlex.quote(
                "sh -c " + shlex.quote(
                    "sh -c " + shlex.quote(
                        "sh -c " + shlex.quote(
                            "sh -c " + shlex.quote("bash tortoise-session-end.sh")
                        )
                    )
                )
            ),
            {"PATH": "/usr/bin:/bin"},
        ),
        # #7: shell-local PATH and cwd symlink references
        ('PATH="$HOME:/usr/bin:/bin" exec mywrap', {"PATH": "/usr/bin:/bin"}),
        ('env PATH="$HOME:/usr/bin:/bin" mywrap', {"PATH": "/usr/bin:/bin"}),
        ("cd ~ && ./mywrap", {"PATH": "/usr/bin:/bin"}),
        ("env -C ~ ./mywrap", {"PATH": "/usr/bin:/bin"}),
        # #8 positive: fd 3 duped onto fd 0 and explicit 0<
        ("sh 3< tortoise-session-end.sh 0<&3", {"PATH": "/usr/bin:/bin"}),
        ("sh 0< tortoise-session-end.sh", {"PATH": "/usr/bin:/bin"}),
    ]
    for cmd_raw, h_env in ambig_cases:
        cmd = cmd_raw.strip()
        got = hook_install._classify_companion_handler_command(
            cmd, r10_expected, end_spec, layout, r10_root,
            handler_env=h_env, source_dir=r10_grok_hooks.parent,
        )
        assert got == "ambiguous", f"expected ambiguous for {cmd!r} ({h_env}), got {got!r}"
        extra_doc = json.loads(r10_orig_grok)
        extra_doc["hooks"]["Stop"] = [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": cmd, "env": h_env}],
        }]
        r10_grok_hooks.write_text(json.dumps(extra_doc), encoding="utf-8")
        rm_r10 = remove_capture("cursor", home=h_r10_sh, include_inject=True)
        assert not rm_r10.ok, f"remove should refuse for {cmd!r}"
        assert r10_script.exists()

    foreign_cases = [
        # #4 negative: -name '*.log' precedes -print
        (r"find ~ -type f -name '*.log' -print | xargs sh", {"PATH": "/usr/bin:/bin"}),
        # #8 negative: non-stdin fd 3 and overridden fd 0
        ("sh 3< tortoise-session-end.sh", {"PATH": "/usr/bin:/bin"}),
        ("sh < tortoise-session-end.sh < /dev/null", {"PATH": "/usr/bin:/bin"}),
        (r"""printf '%s\n' "$'tortoise-session-en\x64.sh'" | bash </dev/null""", {"PATH": "/usr/bin:/bin"}),
        # #9 negative: non-executing find and non-executable symlink argument
        (r"find ~ -type f -exec sh -c 'echo ok' \;", {"PATH": "/usr/bin:/bin"}),
        ("find ~/.cursor/hooks -type f -print", {"PATH": "/usr/bin:/bin"}),
        ("echo mywrap", {"PATH": f"{h_r10_sh}:/usr/bin:/bin"}),
    ]
    for cmd, h_env in foreign_cases:
        got = hook_install._classify_companion_handler_command(
            cmd, r10_expected, end_spec, layout, r10_root,
            handler_env=h_env, source_dir=r10_grok_hooks.parent,
        )
        assert got == "foreign", f"expected foreign for {cmd!r} ({h_env}), got {got!r}"
    f_doc = json.loads(r10_orig_grok)
    f_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [{"type": "command", "command": cmd, "env": h_env} for cmd, h_env in foreign_cases],
    }]
    r10_grok_hooks.write_text(json.dumps(f_doc), encoding="utf-8")
    assert remove_capture("cursor", home=h_r10_sh, include_inject=True).ok
    assert not r10_script.exists()

    # Round-11 #1 (P1): wrong-case registration must still require target lock.
    h_r11_wc = tmp_path / "r11-wc-lock"
    h_r11_wc.mkdir()
    monkeypatch.setenv("HOME", str(h_r11_wc))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r11_wc).ok
    wc_grok = h_r11_wc / ".grok"
    (wc_grok / hook_install.COMPANION_TARGET_LOCK_NAME).unlink(missing_ok=True)
    wc_file = wc_grok / "hooks" / "tortoise.json"
    if not hook_install._is_case_insensitive_fs(h_r11_wc):
        wc_file.rename(wc_grok / "hooks" / "TORTOISE.json")
    else:
        wc_file.rename(wc_grok / "hooks" / "tortoise.tmp.json")
    wc_grok.chmod(0o555)
    try:
        if os.geteuid() != 0:
            if not hook_install._is_case_insensitive_fs(h_r11_wc):
                wc_res = remove_capture("cursor", home=h_r11_wc, include_inject=True)
                assert not wc_res.ok, wc_res
                assert "cannot lock" in (wc_res.error or "").lower(), wc_res.error
                assert (wc_grok / "hooks" / "TORTOISE.json").exists()
            else:
                orig_disc = hook_install._companion_dir_discoverability
                with monkeypatch.context() as mp_wc:
                    mp_wc.setattr(
                        hook_install,
                        "_companion_dir_discoverability",
                        lambda p, **kw: ("wrong_case", "TORTOISE.json")
                        if Path(p) == wc_file else orig_disc(p, **kw),
                    )
                    wc_res = remove_capture("cursor", home=h_r11_wc, include_inject=True)
                assert not wc_res.ok, wc_res
                assert "cannot lock" in (wc_res.error or "").lower(), wc_res.error
                assert (h_r11_wc / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    finally:
        wc_grok.chmod(0o755)

    # Round-11 #2 (P2): regular-file `$GROK_HOME/hooks` source is scanned.
    h_r11_hf = tmp_path / "r11-hooks-file"
    h_r11_hf.mkdir()
    monkeypatch.setenv("HOME", str(h_r11_hf))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r11_hf).ok
    hf_dir = h_r11_hf / ".grok" / "hooks"
    hf_bytes = (hf_dir / "tortoise.json").read_text(encoding="utf-8")
    (hf_dir / "tortoise.json").unlink()
    hf_dir.rmdir()
    hf_dir.write_text(hf_bytes, encoding="utf-8")
    assert not remove_capture("cursor", home=h_r11_hf, include_inject=True).ok
    assert (h_r11_hf / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()

    # Round-11 #10 (P2): pre-install unreadable copy blocks fresh install/upgrade/detect.
    h_r11_pre = tmp_path / "r11-pre-unreadable"
    (h_r11_pre / ".grok" / "hooks").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h_r11_pre))
    monkeypatch.delenv("GROK_HOME", raising=False)
    pre_backup = h_r11_pre / ".grok" / "hooks" / "backup.json"
    pre_backup.write_text('{"hooks": {}}\n', encoding="utf-8")
    pre_backup.chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert any(
                f.blocking and f.source == "companion"
                for f in hook_install.detect_install(
                    h_r11_pre / ".cursor", "cursor", home=h_r11_pre,
                )
            )
            assert not install_capture("cursor", home=h_r11_pre).ok
            assert hook_install.upgrade_install(
                h_r11_pre / ".cursor", "cursor", home=h_r11_pre,
            ).refused is not None
    finally:
        pre_backup.chmod(0o644)
    pre_backup.unlink()

    # Round-11 #11 (P2): non-regular entries (mode-000 FIFO, dir, Unix socket)
    # and non-UTF-8 filenames are ignored instead of falsely blocking.
    import socket as _sock
    import tempfile as _tf
    assert not hook_install._is_grok_discoverable_json_name("bad\udcff.json")
    h_r11_nr = tmp_path / "r11-nonreg"
    h_r11_nr.mkdir()
    monkeypatch.setenv("HOME", str(h_r11_nr))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r11_nr).ok
    nr_dir = h_r11_nr / ".grok" / "hooks"
    nr_cov = {k for k in [hook_install._companion_hardlink_entry_key(nr_dir / "tortoise.json")] if k is not None}
    nr_entry = nr_dir / "backup.json"
    if hasattr(os, "mkfifo"):
        os.mkfifo(nr_entry, 0o000)
        try:
            assert not hook_install._companion_discoverable_referencing_files(
                layout, h_r11_nr / ".cursor", h_r11_nr, [end_spec],
                covered_entries=nr_cov, require_unreadable=True,
            )
        finally:
            nr_entry.unlink()
    nr_entry.mkdir(mode=0o000)
    try:
        assert not hook_install._companion_discoverable_referencing_files(
            layout, h_r11_nr / ".cursor", h_r11_nr, [end_spec],
            covered_entries=nr_cov, require_unreadable=True,
        )
    finally:
        nr_entry.chmod(0o755)
        nr_entry.rmdir()
    with _tf.TemporaryDirectory(dir="/tmp") as sdir:
        spath = Path(sdir) / "s.sock"
        srv = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        try:
            srv.bind(str(spath))
            os.symlink(spath, nr_entry)
            assert not hook_install._companion_discoverable_referencing_files(
                layout, h_r11_nr / ".cursor", h_r11_nr, [end_spec],
                covered_entries=nr_cov, require_unreadable=True,
            )
        finally:
            nr_entry.unlink(missing_ok=True)
            srv.close()

    # Round-11 #7, #8, #9, #15 (P2): secondary dir/dangling symlink upgrade
    # refusal, dotfiles symlink repeat install, unresolvable ~nosuchuser with
    # absolute GROK_HOME, and target-lock dir preflight on primary & secondary.
    h_r11_sec = tmp_path / "r11-sec-parity"
    h_r11_sec.mkdir()
    r11_custom = tmp_path / "r11-sec-custom"
    monkeypatch.setenv("HOME", str(h_r11_sec))
    monkeypatch.setenv("GROK_HOME", str(r11_custom))
    assert install_capture("cursor", home=h_r11_sec).ok
    sec_hooks = h_r11_sec / ".grok" / "hooks"
    sec_hooks.mkdir(parents=True, exist_ok=True)
    sec_tj = sec_hooks / "tortoise.json"
    sec_tj.mkdir()
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_r11_sec / ".cursor", "cursor", home=h_r11_sec)
    )
    assert not install_capture("cursor", home=h_r11_sec).ok
    assert hook_install.upgrade_install(
        h_r11_sec / ".cursor", "cursor", home=h_r11_sec,
    ).refused is not None
    assert not remove_capture("cursor", home=h_r11_sec, include_inject=True).ok
    sec_tj.rmdir()

    # Dangling secondary TORTOISE.JSON symlink must refuse detect/install/upgrade/remove.
    sec_dangling = sec_hooks / "TORTOISE.JSON"
    sec_dangling.symlink_to(tmp_path / "does-not-exist.json")
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_r11_sec / ".cursor", "cursor", home=h_r11_sec)
    )
    assert not install_capture("cursor", home=h_r11_sec).ok
    assert hook_install.upgrade_install(
        h_r11_sec / ".cursor", "cursor", home=h_r11_sec,
    ).refused is not None
    assert not remove_capture("cursor", home=h_r11_sec, include_inject=True).ok
    sec_dangling.unlink()

    # Secondary target-lock replaced with directory refuses detect/install/upgrade/remove.
    sec_tj.write_text('{"hooks": {}}\n', encoding="utf-8")
    sec_lock_dir = h_r11_sec / ".grok" / hook_install.COMPANION_TARGET_LOCK_NAME
    sec_lock_dir.mkdir()
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_r11_sec / ".cursor", "cursor", home=h_r11_sec)
    )
    assert not install_capture("cursor", home=h_r11_sec).ok
    assert hook_install.upgrade_install(
        h_r11_sec / ".cursor", "cursor", home=h_r11_sec,
    ).refused is not None
    assert not remove_capture("cursor", home=h_r11_sec, include_inject=True).ok
    sec_lock_dir.rmdir()
    sec_tj.unlink()

    # Primary target-lock replaced with directory refuses detect too.
    pri_lock = r11_custom / hook_install.COMPANION_TARGET_LOCK_NAME
    pri_lock.unlink(missing_ok=True)
    pri_lock.mkdir()
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_r11_sec / ".cursor", "cursor", home=h_r11_sec)
    )
    assert not install_capture("cursor", home=h_r11_sec).ok
    assert hook_install.upgrade_install(
        h_r11_sec / ".cursor", "cursor", home=h_r11_sec,
    ).refused is not None
    assert not remove_capture("cursor", home=h_r11_sec, include_inject=True).ok
    pri_lock.rmdir()

    # #9: unresolvable ~nosuchuser with absolute GROK_HOME refuses cleanly (never raises).
    nsu_res = hook_install.upgrade_install(
        h_r11_sec / ".cursor", "cursor", home=Path("~nosuchuser"),
    )
    assert nsu_res.refused is not None

    # #8b: ~/.grok -> $GROK_HOME dotfiles symlink passes repeat install cleanly.
    h_r11_dot = tmp_path / "r11-dot-repeat"
    h_r11_dot.mkdir()
    dot_custom = tmp_path / "r11-dot-custom"
    dot_custom.mkdir()
    os.symlink(dot_custom, h_r11_dot / ".grok")
    monkeypatch.setenv("HOME", str(h_r11_dot))
    monkeypatch.setenv("GROK_HOME", str(dot_custom))
    assert install_capture("cursor", home=h_r11_dot).ok
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(h_r11_dot / ".cursor", "cursor", home=h_r11_dot)
    )
    assert install_capture("cursor", home=h_r11_dot).ok
    assert hook_install.upgrade_install(
        h_r11_dot / ".cursor", "cursor", home=h_r11_dot,
    ).ok
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Round-11 #3, #4, #5, #6, #12, #13, #14 (P2): shell edge cases.
    h_r11_sh = tmp_path / "r11-shell"
    h_r11_sh.mkdir()
    monkeypatch.setenv("HOME", str(h_r11_sh))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r11_sh).ok
    r11_root = h_r11_sh / ".cursor"
    r11_gh = h_r11_sh / ".grok" / "hooks" / "tortoise.json"
    r11_orig = r11_gh.read_text(encoding="utf-8")
    r11_script = r11_root / "hooks" / "tortoise-session-end.sh"
    (h_r11_sh / "mywrap").symlink_to(r11_script)
    (r11_gh.parent / "srcwrap").symlink_to(r11_script)
    r11_exp = hook_install._companion_spec_command(layout, end_spec, r11_root)

    r11_ambig = [
        # #3: nested shell & subshell cwd inheritance
        ("cd ~ && sh -c ./mywrap", {"PATH": "/usr/bin:/bin"}),
        ("cd ~ && sh -c 'exec ./mywrap'", {"PATH": "/usr/bin:/bin"}),
        ("cd ~ && (cd /tmp && true) && ./mywrap", {"PATH": "/usr/bin:/bin"}),
        # #4: stacked wrappers preserving PATH and cwd
        ('exec env PATH="$HOME:/usr/bin:/bin" mywrap', {"PATH": "/usr/bin:/bin"}),
        ("exec env -C ~ ./mywrap", {"PATH": "/usr/bin:/bin"}),
        # #5: fd dup/move forms
        ("cd ~ && sh 3<mywrap 0>&3", {"PATH": "/usr/bin:/bin"}),
        ('cd ~ && bash -c "sh 3<mywrap 0<&3-"', {"PATH": "/usr/bin:/bin"}),
        # #6: globbed symlink aliases
        ("~/mywra?", {"PATH": "/usr/bin:/bin"}),
        ("cd ~ && ./mywra?", {"PATH": "/usr/bin:/bin"}),
        # Indirect command-substitution exec of symlink alias
        ('exec "$(echo ~/mywrap)"', {"PATH": "/usr/bin:/bin"}),
    ]
    for cmd, h_env in r11_ambig:
        got = hook_install._classify_companion_handler_command(
            cmd, r11_exp, end_spec, layout, r11_root,
            handler_env=h_env, source_dir=r11_gh.parent,
        )
        assert got == "ambiguous", f"expected ambiguous for {cmd!r}, got {got!r}"

    r11_foreign = [
        # #5 negative: fd 3 overwritten by 3>/dev/null before 0<&3
        ("cd ~ && sh 3<mywrap 3>/dev/null 0<&3", {"PATH": "/usr/bin:/bin"}),
        # #12 negative: non-executing find pipelines
        (r"find ~ -type f -exec sh -c 'echo ok' _ {} \;", {"PATH": "/usr/bin:/bin"}),
        ("find ~ -type f -print | xargs -n1 sh /dev/null", {"PATH": "/usr/bin:/bin"}),
        ("find ~ -type f -print | sort | xargs -n1 sh </dev/null", {"PATH": "/usr/bin:/bin"}),
        ("find ~ -type f | echo xargs sh", {"PATH": "/usr/bin:/bin"}),
        # #13 negative: non-executable symlink arguments
        ("echo ~/mywrap", {"PATH": "/usr/bin:/bin"}),
        ("echo srcwrap", {"PATH": "/usr/bin:/bin"}),
        # #14 negative: non-ASCII superscript digit never raises ValueError
        ("echo ²>/dev/null", {"PATH": "/usr/bin:/bin"}),
    ]
    for cmd, h_env in r11_foreign:
        got = hook_install._classify_companion_handler_command(
            cmd, r11_exp, end_spec, layout, r11_root,
            handler_env=h_env, source_dir=r11_gh.parent,
        )
        assert got == "foreign", f"expected foreign for {cmd!r}, got {got!r}"
    # Confirm public detection does not raise on `echo ²>/dev/null` and removal succeeds.
    f11_doc = json.loads(r11_orig)
    f11_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [{"type": "command", "command": cmd, "env": h_env} for cmd, h_env in r11_foreign],
    }]
    r11_gh.write_text(json.dumps(f11_doc), encoding="utf-8")
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(r11_root, "cursor", home=h_r11_sh)
    )
    assert remove_capture("cursor", home=h_r11_sh, include_inject=True).ok
    assert not r11_script.exists()

    # Round-12 (P2): unrelated command substitutions must stay foreign across
    # detect/install/upgrade/remove while reconstructed script paths stay ambiguous.
    h_r12 = tmp_path / "r12-cmdsub-foreign"
    h_r12.mkdir()
    monkeypatch.setenv("HOME", str(h_r12))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r12).ok
    r12_root = h_r12 / ".cursor"
    r12_gh = h_r12 / ".grok" / "hooks" / "tortoise.json"
    r12_orig = r12_gh.read_text(encoding="utf-8")
    r12_exp = hook_install._companion_spec_command(layout, end_spec, r12_root)
    r12_foreign = [
        "echo session-log",
        "echo audit-log $(date)",
        "echo session-log $(date)",
        "echo session-log $((1+2))",
        "echo 'session-log $(date)'",
        "echo 'prefix $(printf %s tortoise- session-end.sh)'",
        'echo "$(date)" >> /tmp/session-events.log',
    ]
    for cmd in r12_foreign:
        got = hook_install._classify_companion_handler_command(
            cmd, r12_exp, end_spec, layout, r12_root, source_dir=r12_gh.parent,
        )
        assert got == "foreign", f"expected foreign for {cmd!r}, got {got!r}"
    r12_doc = json.loads(r12_orig)
    r12_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [{"type": "command", "command": cmd} for cmd in r12_foreign],
    }]
    r12_gh.write_text(json.dumps(r12_doc), encoding="utf-8")
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(r12_root, "cursor", home=h_r12)
    )
    assert install_capture("cursor", home=h_r12).ok
    assert hook_install.upgrade_install(r12_root, "cursor", dry_run=True, home=h_r12).ok
    assert remove_capture("cursor", home=h_r12, include_inject=True).ok

    # Round-12 (P3): primary target-lock directory yields exactly one diagnostic.
    h_r12_lk = tmp_path / "r12-single-lock-diag"
    h_r12_lk.mkdir()
    monkeypatch.setenv("HOME", str(h_r12_lk))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r12_lk).ok
    lk12 = h_r12_lk / ".grok" / hook_install.COMPANION_TARGET_LOCK_NAME
    lk12.unlink(missing_ok=True)
    lk12.mkdir()
    lk12_findings = [
        f for f in hook_install.detect_install(h_r12_lk / ".cursor", "cursor", home=h_r12_lk)
        if f.blocking and f.source == "companion" and hook_install.COMPANION_TARGET_LOCK_NAME in f.detail
    ]
    assert len(lk12_findings) == 1, lk12_findings
    lk12.rmdir()

    # Round-13 #5 (256-entry cap): alias beyond 270 sibling files still blocks.
    h_r13_cap = tmp_path / "r13-find-270"
    h_r13_cap.mkdir()
    monkeypatch.setenv("HOME", str(h_r13_cap))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r13_cap).ok
    for di in range(270):
        (h_r13_cap / f"d_{di:03d}").write_text("x", encoding="utf-8")
    os.symlink(
        h_r13_cap / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_r13_cap / "zzz_mywrap",
    )
    r13_cap_gh = h_r13_cap / ".grok" / "hooks" / "tortoise.json"
    r13_cap_doc = json.loads(r13_cap_gh.read_text(encoding="utf-8"))
    r13_cap_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [{
            "type": "command",
            "command": "find ~ -maxdepth 1 -name zzz_mywrap -exec {} \\;",
        }],
    }]
    r13_cap_gh.write_text(json.dumps(r13_cap_doc), encoding="utf-8")
    assert not remove_capture("cursor", home=h_r13_cap, include_inject=True).ok
    assert (h_r13_cap / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()

    # Round-13 #6: unrelated pipeline before a shell stays foreign end-to-end.
    h_r13_pipe = tmp_path / "r13-pipe-scope"
    h_r13_pipe.mkdir()
    monkeypatch.setenv("HOME", str(h_r13_pipe))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r13_pipe).ok
    os.symlink(
        h_r13_pipe / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_r13_pipe / "mywrap",
    )
    r13_pipe_gh = h_r13_pipe / ".grok" / "hooks" / "tortoise.json"
    r13_pipe_doc = json.loads(r13_pipe_gh.read_text(encoding="utf-8"))
    r13_pipe_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [
            {"type": "command", "command": "echo ~/mywrap | grep foo; echo : | sh"},
            {"type": "command", "command": "echo ~/mywrap | xargs echo; echo : | sh"},
        ],
    }]
    r13_pipe_gh.write_text(json.dumps(r13_pipe_doc), encoding="utf-8")
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(
            h_r13_pipe / ".cursor", "cursor", home=h_r13_pipe,
        )
    )
    assert install_capture("cursor", home=h_r13_pipe).ok
    assert hook_install.upgrade_install(
        h_r13_pipe / ".cursor", "cursor", dry_run=True, home=h_r13_pipe,
    ).ok
    assert remove_capture("cursor", home=h_r13_pipe, include_inject=True).ok

    # Round-13 #7: Grok compat global settings files (~/.claude/settings*.json)
    # block removal when referencing Cursor scripts, while normal Claude hooks
    # referencing ~/.claude/hooks/... stay foreign.
    for compat_name in ("settings.json", "settings.local.json"):
        h_r13_cl = tmp_path / f"r13-claude-{compat_name}"
        h_r13_cl.mkdir()
        monkeypatch.setenv("HOME", str(h_r13_cl))
        monkeypatch.delenv("GROK_HOME", raising=False)
        assert install_capture("cursor", home=h_r13_cl).ok
        cl_file = h_r13_cl / ".claude" / compat_name
        cl_file.parent.mkdir(parents=True, exist_ok=True)
        cl_script = str(h_r13_cl / ".cursor" / "hooks" / "tortoise-session-end.sh")
        cl_file.write_text(
            json.dumps({
                "hooks": {
                    "Stop": [{
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": cl_script}],
                    }],
                },
            }),
            encoding="utf-8",
        )
        assert any(
            f.blocking and f.source == "companion"
            for f in hook_install.detect_install(
                h_r13_cl / ".cursor", "cursor", home=h_r13_cl,
            )
        ), compat_name
        assert not remove_capture("cursor", home=h_r13_cl, include_inject=True).ok
        assert Path(cl_script).exists()
    h_r13_cl_ok = tmp_path / "r13-claude-foreign"
    h_r13_cl_ok.mkdir()
    monkeypatch.setenv("HOME", str(h_r13_cl_ok))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r13_cl_ok).ok
    cl_ok_file = h_r13_cl_ok / ".claude" / "settings.json"
    cl_ok_file.parent.mkdir(parents=True, exist_ok=True)
    cl_ok_file.write_text(
        json.dumps({
            "hooks": {
                "Stop": [{
                    "matcher": "*",
                    "hooks": [{
                        "type": "command",
                        "command": str(
                            h_r13_cl_ok / ".claude" / "hooks" / "tortoise-session-end.sh",
                        ),
                    }],
                }],
            },
        }),
        encoding="utf-8",
    )
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(
            h_r13_cl_ok / ".cursor", "cursor", home=h_r13_cl_ok,
        )
    )
    assert remove_capture("cursor", home=h_r13_cl_ok, include_inject=True).ok

    # Harmless non-executing bindings stay foreign across lifecycle.
    h_r14_b = tmp_path / "r14-harmless-bindings"
    h_r14_b.mkdir()
    monkeypatch.setenv("HOME", str(h_r14_b))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r14_b).ok
    os.symlink(
        h_r14_b / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_r14_b / "mywrap",
    )
    r14_b_gh = h_r14_b / ".grok" / "hooks" / "tortoise.json"
    r14_b_doc = json.loads(r14_b_gh.read_text(encoding="utf-8"))
    r14_b_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [
            {"type": "command", "command": 'for x in ~/mywrap; do echo "$x"; done'},
            {"type": "command", "command": 'printf -v P %s ~/mywrap; echo "$P"'},
            {"type": "command", "command": 'A=(~/mywrap); echo "${A[@]}"'},
        ],
    }]
    r14_b_gh.write_text(json.dumps(r14_b_doc), encoding="utf-8")
    assert not any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(
            h_r14_b / ".cursor", "cursor", home=h_r14_b,
        )
    )
    assert install_capture("cursor", home=h_r14_b).ok
    assert hook_install.upgrade_install(
        h_r14_b / ".cursor", "cursor", dry_run=True, home=h_r14_b,
    ).ok
    assert remove_capture("cursor", home=h_r14_b, include_inject=True).ok

    # Symlinked settings file in another directory resolves
    # relative commands against the discovery path (config.rs:505).
    h_r14_sym = tmp_path / "r14-symlink-settings-dir"
    h_r14_sym.mkdir()
    monkeypatch.setenv("HOME", str(h_r14_sym))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r14_sym).ok
    os.symlink(
        h_r14_sym / ".cursor" / "hooks" / "tortoise-session-end.sh",
        h_r14_sym / "mywrap",
    )
    r14_sym_gh = h_r14_sym / ".grok" / "hooks" / "tortoise.json"
    r14_sym_doc = json.loads(r14_sym_gh.read_text(encoding="utf-8"))
    r14_sym_doc["hooks"]["Stop"] = [{
        "matcher": "*",
        "hooks": [{"type": "command", "command": "mywrap"}],
    }]
    r14_sym_gh.write_text(json.dumps(r14_sym_doc), encoding="utf-8")
    linked_json = h_r14_sym / "linked.json"
    linked_json.symlink_to(r14_sym_gh)
    alt_grok = h_r14_sym / "alt-grok"
    alt_grok.mkdir()
    (alt_grok / "hooks-paths").write_text(f"{linked_json}\n", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(alt_grok))
    assert any(
        f.blocking and f.source == "companion"
        for f in hook_install.detect_install(
            h_r14_sym / ".cursor", "cursor", home=h_r14_sym,
        )
    )
    assert not remove_capture("cursor", home=h_r14_sym, include_inject=True).ok
    assert (h_r14_sym / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Benign symlink with only exclusive Tortoise hooks still allows removal.
    h_r14_sym_ok = tmp_path / "r14-symlink-settings-ok"
    h_r14_sym_ok.mkdir()
    monkeypatch.setenv("HOME", str(h_r14_sym_ok))
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert install_capture("cursor", home=h_r14_sym_ok).ok
    linked_ok = h_r14_sym_ok / "linked.json"
    linked_ok.symlink_to(h_r14_sym_ok / ".grok" / "hooks" / "tortoise.json")
    alt_grok_ok = h_r14_sym_ok / "alt-grok"
    alt_grok_ok.mkdir()
    (alt_grok_ok / "hooks-paths").write_text(f"{linked_ok}\n", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(alt_grok_ok))
    assert remove_capture("cursor", home=h_r14_sym_ok, include_inject=True).ok
    monkeypatch.delenv("GROK_HOME", raising=False)


def test_grok_companion_17368_shell_classifier_gaps(tmp_path, monkeypatch):
    """PR #17368 round-4 gaps: heredoc pipes, exact-path feeds, xargs -a,
    dynamic wrapper operands, arithmetic subscripts, `in` spans, `&>`, popd and
    shell-local cwd variables all fail closed."""
    monkeypatch.delenv("GROK_HOME", raising=False)
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    assert install_capture("cursor", home=h).ok
    root = h / ".cursor"
    hooks_dir = root / "hooks"
    end = str(hooks_dir / "tortoise-session-end.sh")
    layout = hook_install.get_layout("cursor")
    end_spec = next(s for s in layout.scripts if s.name == "tortoise-session-end.sh")
    expected = hook_install._companion_spec_command(layout, end_spec, root)
    src_dir = h / ".grok" / "hooks"
    (h / "mywrap").symlink_to(hooks_dir / "tortoise-session-end.sh")
    (h / "work").mkdir()
    (h / "work" / "innerwrap").symlink_to(hooks_dir / "tortoise-session-end.sh")
    (h / "other" / "sub").mkdir(parents=True)
    (h / "other" / "sub" / "innerwrap").symlink_to(
        hooks_dir / "tortoise-session-end.sh"
    )

    def cls(cmd, env=None):
        return hook_install._classify_companion_handler_command(
            cmd, expected, end_spec, layout, root,
            handler_env=env, source_dir=src_dir,
        )

    for cmd, env in (
        # 1. heredoc body piped into a shell
        ("cat <<EOF | sh\n~/mywrap\nEOF", None),
        # 2. exact installed path fed via heredoc / xargs stdin
        (f"sh <<EOF\n{end}\nEOF", None),
        ('xargs env <<< "$P"', {"P": end}),
        # 3. xargs -a / --arg-file process substitution (separated and attached)
        ('P=~/mywrap; xargs -a <(printf \'%s\\n\' "$P") env', None),
        ("xargs -a <(printf '%s\\n' ~/mywrap) env", None),
        ("xargs --arg-file=<(printf '%s\\n' ~/mywrap) env", None),
        ('P=~/mywrap; xargs -a<(echo $P) env', None),
        ("xargs -a<(printf '%s\\n' ~/mywrap) env", None),
        ('P=~/mywrap; xargs -n1 -a<(echo $P) env', None),
        (f"xargs -a<(printf '%s\\n' {end}) env", None),
        ('P=~/mywrap; exec 0<<< "$P"; xargs env', None),
        ('P=~/mywrap; exec 0< <(printf \'%s\\n\' "$P"); xargs env', None),
        ('P=~/mywrap; exec 0< <(printf \'%s\\n\' "$P"); xargs -I{} env {}', None),
        ('P=~/mywrap; exec 0< <(printf \'%s\\n\' "$P"); xargs -a /dev/stdin env', None),
        ('P=~/mywrap; exec 0< <(printf \'%s\\n\' "$P"); xargs sh < /dev/stdin', None),
        ('P=~/mywrap; exec 0< <(printf \'%s\\n\' "$P"); xargs sh < /dev/fd/0', None),
        ('P=~/mywrap; exec 3<<< "$P"; xargs env <&3', None),
        ("exec 3<<< ~/mywrap; exec 0<&3; xargs env", None),
        ("exec 0<<< ~/mywrap; exec 3<&0; xargs env <&3", None),
        ("exec 3<<< ~/mywrap; exec 0<&3; xargs -a /dev/stdin env", None),
        ("exec 3<<< ~/mywrap; exec 0<&3; xargs sh < /dev/stdin", None),
        ("exec 3<<< ~/mywrap; exec 0<&3; sh", None),
        ("exec 3<<< ~/mywrap; exec 0<&3; sh < /dev/stdin", None),
        ("exec 3<<< ~/mywrap; exec 0<&3; . /dev/stdin", None),
        ("exec 3< ~/mywrap; exec 0<&3-; sh", None),
        ("exec 3< ~/mywrap; exec 4<&3 3<&-; sh <&4", None),
        ("exec 3< ~/mywrap; exec 0<&3 3<&-; sh", None),
        ("exec 3< ~/mywrap; exec 4<&3; exec 0<&4-; sh", None),
        ("exec 3< ~/mywrap; exec 0<&3 3</dev/null; sh", None),
        ("cd ~/work; cd ~; pushd -n -; cd /tmp; popd; ./mywrap", None),
        # 4. dynamic operands to wrappers / coproc / tar exec options
        ('P=~/mywrap; coproc "$P"', None),
        ('P=~/mywrap; systemd-run -- "$P"', None),
        ('P=~/mywrap; chroot / "$P"', None),
        ('P=~/mywrap; strace "$P"', None),
        ('P=~/mywrap; script -c "$P"', None),
        ("tar -I ~/mywrap -cf /dev/null /dev/null", None),
        ("tar --use-compress-program ~/mywrap -cf /dev/null /dev/null", None),
        ("tar --checkpoint=1 --checkpoint-action=exec=~/mywrap -cf /dev/null /dev/null", None),
        ("tar --to-command=~/mywrap -xf arch.tar", None),
        ("tar -I~/mywrap -cf /dev/null /dev/null", None),
        (f"tar -I{h / 'mywrap'} -cf /dev/null /dev/null", None),
        (f"tar -cI{h / 'mywrap'} -f /dev/null /dev/null", None),
        (f"tar -cvI{h / 'mywrap'} -f /dev/null /dev/null", None),
        # 5. arithmetic array subscripts beyond +/-, including unevaluable ones
        ('k=2; A[k*2]=~/my; "${A[k*2]}wrap"', None),
        ('k=2; A[k/2]=~/my; "${A[k/2]}wrap"', None),
        ('k=2; A[k%3]=~/my; "${A[k%3]}wrap"', None),
        ('k=2; A[k<<1]=~/my; "${A[k<<1]}wrap"', None),
        ('k=2; A[(k+1)]=~/my; "${A[(k+1)]}wrap"', None),
        ('k=3; A[k++]=~/my; "${A[3]}wrap"', None),
        ('k=2; A[2]=~/my; "${A[$k]}wrap"', None),
        ('k=2; A[2]=~/my; "${A[${k}]}wrap"', None),
        ('A["2"]=~/my; "${A[2]}wrap"', None),
        ('k=2; A["k"]=~/my; "${A[2]}wrap"', None),
        ('k=2; A[k**1]=~/my; "${A[2]}wrap"', None),
        ('k=2; A[k>1?2:0]=~/my; "${A[2]}wrap"', None),
        ('k=2; A[k=2]=~/my; "${A[2]}wrap"', None),
        ('k=2; A[2#10]=~/my; "${A[2]}wrap"', None),
        ('k=2; A[2]=~/my; "${A[k**1]}wrap"', None),
        ('A[0]=x; A[k**1]=~/my; "${A}wrap"', None),
        ('k=2; A[k**1]=hello; A+=(~/my); "${A[3]}wrap"', None),
        ('A[0]=x; k=2; A[k**1]=~/my; "${A[@]:1:1}wrap"', None),
        ('A[k**1]=~/my; A+=(wrap); "${A[0]}wrap"', None),
        ('k=2; A[k**1]=~/my; A+=(wrap); "${A[2]}wrap"', None),
        ('k=2; A[k**1]=~/my; A+=(wrap); "${A[3]}wrap"', None),
        ('k=2; A[k**1]=~/my; A+=(wrap); "${A[1]}wrap"', None),
        ('k=2; A[k**1]=~/my; A+=(wrap); "${A}wrap"', None),
        ('A[k**1]=~/my; A+=(w); "${A[0]}${A[1]}rap"', None),
        # 6. bare `in` word must not corrupt following statement spans
        ('echo in\n(P=~/my; "${P}wrap")', None),
        # 7. `&>` redirection keeps `cd` in the current shell
        ("cd ~; cd work &>/dev/null; ./innerwrap", None),
        ("cd ~/work &>/dev/null; ./innerwrap", None),
        # 8. popd and shell-local directory snapshots
        ("cd ~; pushd work; popd; ./mywrap", None),
        ("cd ~; pushd -n work; popd; ./innerwrap", None),
        ("cd /tmp; pushd -n ~; popd; ./mywrap", None),
        ("cd ~; pushd /nonexistent_zz; cd work; popd 2>/dev/null; ./innerwrap", None),
        ("cd ~; pushd -n work; pushd -n /nonexistent_zz; popd 2>/dev/null; ./mywrap", None),
        ("cd ~; pushd -n work; pushd -n /nonexistent_zz; popd 2>/dev/null; popd 2>/dev/null; ./mywrap", None),
        ("cd ~/work; pushd -n sub 2>/dev/null; cd ~/other; popd 2>/dev/null; ./innerwrap", None),
        ("cd ~/work; pushd ~; pushd -n; popd; ./innerwrap", None),
        ("cd ~; pushd /tmp; pushd +1; ./mywrap", None),
        ("cd ~; pushd -n work; popd +1 2>/dev/null; ./mywrap", None),
        (
            "k=40; "
            + " ".join(f"A[{i}]=a{i};" for i in range(32))
            + ' A[k**1]=~/my; "${A[k**1]}wrap"',
            None,
        ),
        (
            "ka=7; kb=7; "
            + " ".join(f"A[{i}]=a{i};" for i in range(7))
            + " A[7]=~/my; "
            + " ".join(f"B[{i}]=b{i};" for i in range(7))
            + ' B[7]=wrap; "${A[ka**1]}${B[kb**1]}"',
            None,
        ),
        ("strace sh -c 'cd ~; ./mywrap'", None),
        ('cd ~; launchdir=$PWD; cd work; cd "$launchdir"; ./mywrap', None),
        # 9. Round-22: fd dup/move, cat stdin paths, nested sh -c stdin,
        #    producer stdin redir, popd OLDPWD/+N/pushd +2, CDPATH, bash octal,
        #    unknown-index += & empty candidates, GNU xargs -a/-ra fd paths.
        (f"echo {end} | sh /dev/fd/3 3<&0", None),
        ("echo ~/mywrap | . /dev/fd/3 3<&0", None),
        ("echo ~/mywrap | sh /dev/fd/3 3<&0 </dev/null", None),
        ("cd ~; echo ./mywrap | sh /dev/fd/3 3<&0-", None),
        ("cd ~; echo ./mywrap | sh 3<&0 0<&3", None),
        ("echo ~/mywrap | cat /dev/stdin | sh", None),
        (f"cat <<A | cat /dev/fd/0 | sh\n{end}\nA", None),
        ("cat <<A | cat /dev/fd/3 3<&0 | sh\n~/mywrap\nA", None),
        (f"echo {end} | sh -c sh", None),
        ("echo ~/mywrap | sh -c 'cat | sh'", None),
        ('echo ~/mywrap | sh -c "sh /dev/fd/3" 3<&0', None),
        (f"sh -c sh <<EOF\n{end}\nEOF", None),
        (f"sh -c 'sh /dev/fd/3' 3<<EOF\n{end}\nEOF", None),
        (f"cat <<EOF | sh -c 'exec sh'\n{end}\nEOF", None),
        ("cd ~; echo ./mywrap | sh -c sh", None),
        ("cd ~; echo ./mywrap | (sh)", None),
        ("cd ~; echo ./mywrap </dev/null | sh", None),
        ("cd ~; printf ./mywrap </dev/null | sh", None),
        ("cd ~; echo ./mywrap <<A | sh\necho ok\nA", None),
        ("bash -c 'cd ~; pushd work; popd; cd -; ./innerwrap'", None),
        ("bash -c 'cd ~; pushd work; pushd; cd -; ./innerwrap'", None),
        ("bash -c 'cd ~; pushd work; popd +1; ./innerwrap'", None),
        ("bash -c 'cd ~; pushd work; popd -0; ./innerwrap'", None),
        ("bash -c 'cd ~; pushd work; pushd /tmp; pushd +2; ./mywrap'", None),
        (f"cd /tmp; CDPATH={h}; cd work; ./innerwrap", None),
        ('bash -c \'A[010]=~/my; "${A[8]}wrap"\'', None),
        ('bash -c \'A[10]=~/my; "${A[012]}wrap"\'', None),
        ('bash -c \'k=2; A[k**1]=~/my; A[k**1]+=wrap; "${A[2]}"\'', None),
        ('bash -c \'k=2; A[2]=~/my; A[k**1]+=wrap; "${A[2]}"\'', None),
        ('bash -c \'k=2; A[k**1]=~/my; A[2]+=wrap; "${A[2]}"\'', None),
        ('bash -c \'k=2; A[k**1]=~/my; A+=(w); "${A[2]}${A[1]}wrap"\'', None),
        ('bash -c \'k=2; A[k**1]=~/my; A+=(w r a p); "${A[2]}${A[3]}${A[4]}${A[5]}${A[6]}"\'', None),
        ("echo ~/mywrap | xargs -a /dev/fd/3 3<&0 env", None),
        (f"xargs -ra/dev/fd/3 env 3<<A\n{h}/mywrap\nA", None),
        ("cd ~; xargs -a /dev/fd/3 env 3<<A\n./mywrap\nA", None),
        ("cd ~; echo ./mywrap | xargs -a /dev/fd/3 env 3<&0 </dev/null", None),
        ("sh <<< 'echo ~/mywrap | sh'", None),
        (f'echo echo "$X" {end} | sh', None),
        # 10. Round-23: static-printer newlines, intermediate pipeline transforms,
        #     </dev/stdin and >&0 inheritance, scoped exec fd closes/subshells,
        #     compound array explicit subscripts and 256-cap overflow, exported
        #     CDPATH propagation, and persisted fd false-refusal fixes.
        ("printf '%s\\n' : ~/mywrap | sh", None),
        (f"printf '%s\\n' : {end} | sh", None),
        ("echo echo ~/mywrap | cut -d' ' -f2 | sh", None),
        (f"echo echo {end} | cut -d' ' -f2 | sh", None),
        (f"printf 'echo %s%s\\n' {hooks_dir}/tortoise- session-end.sh | cut -d' ' -f2 | sh", None),
        ("cd ~; echo echo ./mywrap | cut -d' ' -f2 | sh", None),
        ("echo ~/mywrap | sh </dev/stdin", None),
        ("echo ~/mywrap | cat </dev/stdin | sh", None),
        ("echo ~/mywrap | sh /dev/fd/3 3>&0", None),
        ("echo ~/mywrap | xargs env </dev/stdin", None),
        ("echo ~/mywrap | xargs -ra/dev/fd/3 env 3>&0", None),
        (f"exec 3<{h}/mywrap; (exec 3<&-); bash <&3", None),
        (f"exec 3<{h}/mywrap; false && exec 3<&-; bash <&3", None),
        (f"exec 3<{h}/mywrap; if false; then exec 3<&-; fi; bash <&3", None),
        (f"exec 3<{h}/mywrap; false && exec 3</dev/null; bash <&3", None),
        ('bash -c \'A=([010]=~/my); "${A[8]}wrap"\'', None),
        ('bash -c \'A=(x [010]=~/my wrap); "${A[8]}${A[9]}"\'', None),
        (
            "bash -c 'A=("
            + " ".join(f"a{i}" for i in range(256))
            + ' ~/my); "${A[256]}wrap"\'',
            None,
        ),
        (f"cd /tmp; export CDPATH={h}; sh -c 'cd work && ./innerwrap'", None),
        (f"cd /tmp; CDPATH={h}; export CDPATH; sh -c 'cd work && ./innerwrap'", None),
        (f"cd /tmp; CDPATH={h} sh -c 'cd work && ./innerwrap'", None),
        ("cd /tmp; cd work && ./innerwrap", {"CDPATH": str(h)}),
        (f"exec 0<{h}/mywrap; cat | sh", None),
        (f"exec 3<{h}/mywrap; bash -c 'dd if=/dev/fd/3 | sh'", None),
        (f"exec {{fd}}<{h}/mywrap; bash -c 'sh <&$fd'", None),
        # `xargs -a -` reads its arg-file from stdin, like /dev/stdin.
        ("echo ~/mywrap | xargs -a - env", None),
        ("echo ~/mywrap | xargs -a- env", None),
        ("echo ~/mywrap | xargs --arg-file=- env", None),
        ("xargs -a - env <<< ~/mywrap", None),
        ("xargs -a - env <<EOF\n$HOME/mywrap\nEOF", None),
        # `~+`/`~-` resolve against the shell cwd, which we do not model.
        ("cd ~; ~+/mywrap", None),
        ("cd ~; pushd work; ~+/innerwrap", None),
        ("cd ~; cd work; ~-/mywrap", None),
    ):
        got = cls(cmd, env)
        assert got == "ambiguous", f"expected ambiguous for {cmd!r} ({env}), got {got!r}"

    # Controls that must stay foreign.
    for foreign_cmd in (
        "echo ~/mywrap",
        'echo "$FOO/$BAR"',
        f"printf '%s\\n' {end}",
        # Round-22 valid foreign controls (must not falsely refuse).
        "true <<A | sh\n~/mywrap\nA",
        "true <<A | sh\n~/.cursor/hooks/tortoise-session-end.sh\nA",
        "echo : <<A | sh\n~/mywrap\nA",
        f"cat /dev/null <<A | sh\n{end}\nA",
        "cat /dev/null <<A | sh\n~/mywrap\nA",
        f"echo echo {h}/work/tortoise-session-end.sh | sh",
        f"echo echo {end} | sh",
        "echo echo ~/mywrap | sh",
        f"printf 'echo %s%s\\n' {hooks_dir}/tortoise- session-end.sh | sh",
        "echo echo ~/mywrap | cat | sh",
        "echo echo ~/.cursor/hooks/tortoise-session-end.sh | sh",
        "echo echo ~/.cursor/hooks | sh",
        "echo ~/mywrap | xargs -a /dev/null env",
        f"echo {end} | xargs -a /dev/null env",
        f"echo {end} | xargs --arg-file=/dev/null env",
        "echo ~/mywrap | xargs -a /dev/fd/3 env 3</dev/null",
        f"cat <<A | xargs -a /dev/null env\n{h}/mywrap\nA",
        "bash -c 'cd ~; pushd work; popd; cd -; ./mywrap'",
        "cd ~; pushd /tmp; popd +1; ./mywrap",
        "CDPATH=~; unset CDPATH; cd /tmp; cd work 2>/dev/null; ./innerwrap",
        'sh <<< "echo ~/mywrap"',
        f'sh <<< "echo {end}"',
        'sh -c "echo ok" <<< ~/mywrap',
        f"true {end} | sh",
        # Round-23 valid foreign controls (persisted fds, benign large array, unexported CDPATH).
        f"exec 3<{h}/mywrap; sh -c 'echo /dev/fd/3'",
        f"exec 0<{h}/mywrap; echo : | sh",
        f"exec 0<{h}/mywrap; sh -c 'sh </dev/null'",
        f"exec 3<{h}/mywrap; eval 'echo /dev/fd/3'",
        f"exec 3<{h}/mywrap; exec 3<&-; bash <&3",
        "bash -c 'A=("
        + " ".join(f"a{i}" for i in range(260))
        + '); echo "${A[0]}"\'',
        f"cd /tmp; CDPATH={h}; sh -c 'cd work 2>/dev/null && ./innerwrap'",
    ):
        got = cls(foreign_cmd)
        assert got == "foreign", f"expected foreign for {foreign_cmd!r}, got {got!r}"

    # Upstream runner semantics: quotes are NOT shell metacharacters, and the
    # shell decision is made on the env-expanded command. A quoted exact path
    # (no spaces) is therefore not executed by Grok.
    assert cls('"' + end + '"') == "foreign"
    assert cls('"$P"', {"P": end}) == "foreign"
