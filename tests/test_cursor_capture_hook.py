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
VERSION_MARKER = "# tortoise-hook-version: 12"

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

    Mutation: delete ``# tortoise-hook-version: 12`` from the shipped hook — the
    install then has no generation to compare and this REDs; give the two
    script files different numbers — ``contract_version`` collapses to ``None``
    and the generation pin REDs."""
    for path in (HOOK, SESSION_START_HOOK):
        text = path.read_text(encoding="utf-8")
        assert text.startswith(f"#!/usr/bin/env bash\n{VERSION_MARKER}\n"), (
            path, text[:120])
        assert read_hook_version(path) == 12, path
        assert count_canonical_markers(path) == 1, (
            "exactly one column-0 marker (an in-body mention is not a "
            f"declaration): {path}")
    assert hook_install.contract_version(
        hook_install.get_layout("cursor")) == 12, (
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
        "# tortoise-hook-version: 12", "# tortoise-hook-version: 3"))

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
