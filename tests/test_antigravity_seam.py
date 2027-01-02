"""#15607 stage 2 — the Antigravity seam: hooks.json registration + the shipped hooks.

Google Antigravity reads lifecycle hooks from ``hooks.json`` (GLOBAL
``~/.gemini/config/hooks.json``, WORKSPACE ``<root>/.agents/hooks.json``) and an
``mcpServers`` map from ``mcp_config.json`` (``tortoise/antigravity_config.py``,
pinned by ``tests/test_antigravity_config.py``). What these tests cover is the
CAPTURE half:

1. **The registration shape.** Antigravity's ``hooks.json`` is keyed by HOOK
   NAME, not by event — ``{"tortoise": {"Stop": [handler, …]}}`` — with FLAT
   handlers directly under the event key. This is the one shape fact that
   differs from every sibling seam, and it is why ``HarnessLayout`` grew a
   ``hook_container``: without it the reader and the writer would disagree about
   where the registration lives, and an install would report success over a
   document Antigravity never loads.
2. **The Documented Stop payload drives a real capture.** The INSTALLED hook is
   executed with an Antigravity-shaped stdin payload and a fake ``tortoise`` on
   PATH, and the argv it receives is asserted — harness, transcript, session id.
   The payload field names (``conversationId`` / ``transcriptPath`` /
   ``fullyIdle``, camelCase) come from the hook reference.
3. **The output contract.** ``Stop``'s stdout is parsed as JSON, so the hook
   must print exactly one JSON object and nothing else — a diagnostic leaking
   onto stdout would corrupt the conversation's control flow.
4. **Fail-open.** Nothing resolved, no transcript, a non-idle Stop, a refused
   document: the hook still exits 0, files nothing, and leaves evidence in the
   capture-errors breadcrumb rather than silence.
5. **The parser.** ``parse_antigravity`` reads the LIVE record shape first
   (``type: "USER_INPUT"`` / ``"PLANNER_RESPONSE"``, observed on a live macOS
   session — #16011, mapped since #16012) and keeps the union of the shapes the
   sibling parsers read as fallback. What is pinned is that tolerance: it reads
   both, skips noise, and returns an empty list — never a wrong transcript — for
   a shape it cannot.

⛔ WHAT IS NOT PROVEN HERE, AND MUST NOT BE READ AS PROVEN: nothing below shows
that a live client loads ``hooks.json`` from that path or delivers the ``Stop``
payload the capture half parses — that stdin payload is the one leg still
unobserved on a live run (#15607 unknown 3). The transcript's record types and
the OAuth leg ARE live-verified (#16011 / #16022); the seam's install wiring and
that payload are not.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tortoise import capture_install, hook_install
from tortoise.capture_install import install_capture, remove_capture
from tortoise.session_import.parsers import parse_antigravity, parse_transcript

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "tortoise" / "antigravity-hooks"
STOP_HOOK = HOOKS / "session-end.sh"
START_HOOK = HOOKS / "session-start.sh"

#: How long a detached worker may take to reach its own completion event. Same
#: bound and same reason as `tests/test_cursor_capture_hook.py`: the worker is a
#: `nohup … &` grandchild, so its arrival time is set by the RUNNER.
_WORKER_DEADLINE_S = 60.0


# ── the registration shape ────────────────────────────────────────────────


def test_the_layout_reads_and_writes_a_hook_name_keyed_document(tmp_path):
    """The ONE shape fact that differs from every sibling seam.

    Mutation: set ``hook_container`` back to ``"hooks"`` on the antigravity
    layout — the install then produces ``{"hooks": {...}}`` (a hook named
    "hooks" is at least a valid document, so nothing raises) but
    ``registered_commands`` reads a container the docs describe as a HOOK NAME,
    and the name Antigravity's ``/hooks`` inspector shows stops being ours. The
    assertion on the container key is what REDs.
    """
    layout = hook_install.get_layout("antigravity")
    assert layout.hook_container == "tortoise"
    assert layout.flat_entry is True
    assert layout.flat_entry_cursor_contract is False, (
        "Antigravity's hooks.json has no `version` key and no whole-file "
        "validator — those are CURSOR's file format, not the flat shape's")

    res = install_capture("antigravity", home=tmp_path)
    assert res.ok, res.error
    root = capture_install.antigravity_home(tmp_path)
    assert root == tmp_path / ".gemini" / "config"
    doc = json.loads((root / "hooks.json").read_text())
    assert list(doc) == ["tortoise"], (
        f"the document must be keyed by our hook NAME: {doc}")
    assert "version" not in doc, (
        "Cursor's `version` key in an Antigravity document would define a hook "
        "named 'version'")
    for event in ("Stop", "SessionStart"):
        entries = doc["tortoise"][event]
        assert isinstance(entries, list) and len(entries) == 1, (event, entries)
        handler = entries[0]
        # FLAT handler directly under the event key — the documented shape for
        # Stop/SessionStart ("a list of handlers directly under the event key").
        assert "hooks" not in handler and "matcher" not in handler, handler
        assert str(root / "hooks") in handler["command"], (
            "the command must be the ABSOLUTE installed path — Antigravity "
            "runs the handler from the agent's cwd")


def test_the_two_scripts_are_one_install_contract_generation():
    """Both halves are graded as ONE generation (the Cursor #2122 rule): the
    seam is installed or stale as a pair, so a state where the capture half is
    current and the probe half is old must not read as clean."""
    layout = hook_install.get_layout("antigravity")
    assert hook_install.contract_version(layout) is not None


def test_the_interp_guard_block_is_present_and_shared():
    """A capture hook that cannot run the package must say so, not die with an
    ImportError nobody reads (#4848). The guard block is shared byte-for-byte
    with the sibling seams — pinned repo-wide by
    ``tests/test_4314_inert_hooks.py``; this asserts the pair here simply HAS
    it, so a rewrite of this seam cannot quietly drop the block."""
    for path in (STOP_HOOK, START_HOOK):
        text = path.read_text()
        assert "# BEGIN tortoise-interp-guard (#4848)" in text, path
        assert "# END tortoise-interp-guard (#4848)" in text, path


# ── driving the INSTALLED hook with the documented payload ────────────────


def _fake_tortoise(bindir: Path, log: Path) -> None:
    """A `tortoise` that records its argv and a DONE marker."""
    bindir.mkdir(parents=True, exist_ok=True)
    script = bindir / "tortoise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" >> {log}\n'
        f'echo DONE >> {log}\n',
        encoding="utf-8",
    )
    script.chmod(0o755)


def _install_fake_nohup(bindir: Path) -> Path:
    """A `nohup` shim that records every worker spawn AND its exit.

    The shim waits for the real `nohup` and then writes ``NOHUP-DONE`` — the
    worker's completion EVENT, which is what the negative tests need instead of
    guessing on the clock.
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


def _wait_for_crumb(home: Path, timeout: float = _WORKER_DEADLINE_S) -> Path:
    """Wait for the capture-errors breadcrumb, then return the first one.

    The breadcrumb is the ONE artifact that distinguishes "captured nothing and
    said so" from "captured nothing and said nothing" — a positive event, so a
    bounded wait is enough (no negative window to guess at).
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        crumbs = sorted((home / ".tortoise" / "capture-errors").glob("*.json"))
        if crumbs:
            return crumbs[0]
        time.sleep(0.05)
    raise AssertionError(f"no breadcrumb was written under {home}")


def _wait_for(log: Path, marker: str, timeout: float = _WORKER_DEADLINE_S) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and marker in log.read_text(encoding="utf-8"):
            return
        time.sleep(0.05)
    raise AssertionError(f"{marker!r} never reached {log}")


def _run(hook: Path, stdin_json: str, *, home: Path, tmp_path: Path,
         extra_env: dict[str, str] | None = None, timeout: float = 30):
    bindir = tmp_path / "bin"
    _fake_tortoise(bindir, tmp_path / "capture.log")
    _install_fake_nohup(bindir)
    # ⛔ One literal, no `env.update(extra_env)` merge: `.update(` on a plain dict
    # is an ordinary-word receiver `tools/sdk_privatise.py`'s ratchet counts as
    # UNTYPED residue (it only accepts a `TortoiseSDK` annotation, which this is
    # not), so the merge reds `surface-guard` by +1. Spreading it into the literal
    # is the same dict and adds no untyped receiver.
    env: dict[str, str] = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        # The module fallback must not accidentally find a real checkout.
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
        **(extra_env or {}),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["/bin/bash", str(hook)],
        input=stdin_json, text=True, capture_output=True, env=env,
        timeout=timeout,
    )
    return proc, tmp_path / "capture.log"


def _stop_payload(transcript: Path, *, fully_idle: bool = True,
                  conversation_id: str = "conv-abc-123") -> str:
    """The documented Stop payload (camelCase, from the hook reference).

    ⚠️ Built from the reference, not from a live session — #15607 unknown 3.
    """
    return json.dumps({
        "hookEventName": "Stop",
        "conversationId": conversation_id,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(transcript.parent),
        "workspacePaths": [str(transcript.parent)],
        "cwd": str(transcript.parent),
        "modelName": "gemini-3.6-flash-medium",
        "executionNum": 0,
        "terminationReason": "NO_TOOL_CALL",
        "error": "",
        "fullyIdle": fully_idle,
        "continuationActive": False,
        "lastUserInput": "hello",
    })


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join([
        json.dumps({"role": "user", "content": "we decided to use FalkorDB"}),
        json.dumps({"role": "assistant", "content": "noted"}),
    ]) + "\n", encoding="utf-8")
    return path


def _wait_for_call(log: Path, prefix: list[str],
                   timeout: float = _WORKER_DEADLINE_S) -> list[str]:
    """Wait until `_fake_tortoise` records an invocation starting with `prefix`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists():
            chunks = log.read_text(encoding="utf-8").split("DONE\n")
            for chunk in chunks[:-1]:
                argv = [line for line in chunk.splitlines() if line]
                if argv[:len(prefix)] == prefix:
                    return argv
        time.sleep(0.05)
    raw = log.read_text(encoding="utf-8") if log.exists() else "<missing>"
    raise AssertionError(f"call {prefix!r} never reached {log}; saw:\n{raw}")


def test_the_installed_stop_hook_files_with_the_documented_payload(tmp_path):
    """The load-bearing test: the INSTALLED artifact, a documented payload, the
    argv the capture step receives.

    #17757: Antigravity has no `SessionEnd` event — `Stop` fires after every
    agent turn, so normal conversations take the cheap local spool (`session
    spool`) rather than `sessions import` (which wrote a content-blind receipt
    on Turn 1 and silently dropped Turns 2..N, or churned `imp_<hash>` when
    `conversationId` was omitted).

    Mutation: switch back to `sessions import`, drop `--harness antigravity`, or
    drop `--session-id` — this REDs.
    """
    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    installed = (capture_install.antigravity_home(home) / "hooks"
                 / "tortoise-session-end.sh")
    assert installed.is_file()

    transcript = _transcript(tmp_path)
    proc, log = _run(installed, _stop_payload(transcript), home=home,
                     tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stderr
    _wait_for(log, "DONE")
    argv = log.read_text().split()
    assert argv[:2] == ["session", "spool"], argv
    assert "--harness" in argv and argv[argv.index("--harness") + 1] == (
        "antigravity"), argv
    assert "--file" in argv and argv[argv.index("--file") + 1] == str(
        transcript)
    assert "--session-id" in argv and argv[argv.index("--session-id") + 1] == (
        "conv-abc-123"), argv


def test_the_stop_hook_prints_exactly_one_json_object(tmp_path):
    """`Stop` stdout is parsed as JSON — a single object, nothing else.

    Mutation: `echo` a diagnostic (or let a resolved command's output reach
    stdout) — the JSON parse of this hook's output fails and the client's
    control flow is corrupted. This asserts the WHOLE stdout, so an extra line
    REDs.
    """
    home = tmp_path / "home"
    transcript = _transcript(tmp_path)
    proc, _log = _run(STOP_HOOK, _stop_payload(transcript), home=home,
                      tmp_path=tmp_path)
    assert proc.returncode == 0
    out = proc.stdout.strip()
    assert out.startswith("{") and out.endswith("}")
    assert json.loads(out)["decision"] != "continue", (
        "this seam must never keep a conversation alive — capture is a side "
        "effect, not a reason to continue")
    assert "DONE" not in proc.stdout


def test_a_non_idle_stop_files_nothing(tmp_path):
    """`Stop` fires once per terminated execution loop; `fullyIdle: false`
    means the agent is still working, so a later `Stop` files the session.

    Mutation: ignore `fullyIdle` — the hook files a PARTIAL transcript on every
    intermediate stop."""
    home = tmp_path / "home"
    transcript = _transcript(tmp_path)
    proc, log = _run(STOP_HOOK,
                     _stop_payload(transcript, fully_idle=False),
                     home=home, tmp_path=tmp_path)
    assert proc.returncode == 0
    # ⛔ WAIT ON THE WORKER'S COMPLETION EVENT, NOT ON THE CLOCK. The worker is a
    # `nohup … &` grandchild whose arrival time is set by the runner (see
    # `_WORKER_DEADLINE_S`), so `sleep(0.5)` then `assert not exists` goes blind
    # the instant it expires: the mutation this test names — a hook that ignores
    # `fullyIdle` — would pass on a loaded box.
    _wait_for(tmp_path / "bin" / "nohup.log", "NOHUP-DONE")
    assert not log.exists(), "an intermediate Stop must not file a session"


def test_a_payload_without_a_transcript_leaves_evidence_and_files_nothing(
        tmp_path):
    """The payload leg (#15607 unknown 3) in code: the transcript path is the one
    thing the hook cannot guess. Absent/unreadable, it files nothing AND leaves a
    breadcrumb —
    a hook that captures nothing must leave evidence, never silence (#4314).

    Mutation: drop the breadcrumb call — the install becomes silently inert,
    which is exactly what `session verify` reads as INERT rather than healthy.
    """
    home = tmp_path / "home"
    payload = json.dumps({
        "hookEventName": "Stop",
        "conversationId": "conv-1",
        "transcriptPath": str(tmp_path / "does-not-exist.jsonl"),
        "fullyIdle": True,
    })
    proc, log = _run(STOP_HOOK, payload, home=home, tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stderr
    _wait_for(tmp_path / "bin" / "nohup.log", "NOHUP-DONE")
    assert not log.exists(), "nothing to file — the capture step must not run"
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "an inert run must leave a breadcrumb, not silence"
    crumb = json.loads(crumbs[0].read_text())
    assert crumb["harness"] == "antigravity"
    assert crumb["kind"] == "install-inert"
    assert "transcriptPath" in crumb["detail"]


def test_the_stop_hook_never_fails_the_session_and_always_leaves_evidence(
        tmp_path):
    """Fail-open, AND never silent.

    A payload the hook cannot read at ALL (not a JSON object) must still leave a
    breadcrumb: the `Stop` payload is unverified
    (#15607 unknown 3), so a shape surprise is the plausible failure and it has
    to be REPORTABLE. ⛔ MEASURED BEFORE THIS GUARD: `IDLE` came out empty, the
    idle gate read that as "not finished", and the run exited 0 with no capture
    and no breadcrumb — the exact silence this seam's header promises never to
    produce. Mutation: drop the empty-`IDLE` branch in the worker (or move the
    idle gate above it) and the breadcrumb assertion REDs while the exit-code and
    JSON assertions stay green — which is why they are asserted together.
    """
    home = tmp_path / "home"
    # ⛔ EACH PAYLOAD GETS ITS OWN HOME, so the breadcrumb assertion below is
    # about THAT payload. With one shared home the first case's breadcrumb
    # satisfied the check for the others, and the empty-stdin case — which took
    # a completely different code path (no worker spawned at all) — was
    # invisible. That is how the round-4 fix left one silent branch behind.
    for index, stdin in enumerate(("", "not json at all", "[]")):
        case_home = home / str(index)
        proc, log = _run(STOP_HOOK, stdin, home=case_home, tmp_path=tmp_path)
        assert proc.returncode == 0, (stdin, proc.stderr)
        assert json.loads(proc.stdout)["decision"] != "continue"
        assert not log.exists(), (stdin, "nothing to file — capture must not run")
        crumbs = _wait_for_crumb(case_home)
        crumb = json.loads(crumbs.read_text())
        assert crumb["harness"] == "antigravity", (stdin, crumb)
        assert crumb["kind"] == "install-inert", (stdin, crumb)
        assert "nothing was filed" in crumb["detail"], (stdin, crumb)


def _bare_tool_path(bindir: Path) -> Path:
    """A PATH holding ONLY the coreutils the hook needs — and no ``python3``.

    A GUI-launched Antigravity starts with no shell profile, so this is the
    host class the breadcrumbs exist for. ``/usr/bin`` is deliberately absent:
    keeping it would keep that host's ``python3`` reachable and the test would
    exercise nothing.
    """
    bindir.mkdir(parents=True, exist_ok=True)
    _install_fake_nohup(bindir)
    for tool in ("bash", "cat", "dirname", "basename", "tr", "date",
                 "mkdir", "rm", "mktemp", "sed"):
        found = shutil.which(tool)
        assert found, f"this box has no {tool!r} to build a bare PATH from"
        (bindir / tool).symlink_to(found)
    return bindir


def test_a_host_with_no_python3_leaves_a_breadcrumb_instead_of_silence(
        tmp_path):
    """#15626 review 2 finding 1, reproduced: the worker parsed with a BARE
    ``python3``, so on a PATH without one the parse yielded nothing and the
    hook fell through to the ``IDLE`` test and exited 0 in SILENCE — capturing
    nothing with no evidence, the one failure this file's breadcrumbs exist to
    prevent (#4314).

    The INSTALLED hook is used on purpose: run from the repo checkout, its
    ``../..`` IS a working tree and the resolution ladder would find a usable
    interpreter there (which is the behaviour we want); an installed hook lives
    in ``$HOME/.gemini/config/hooks/``, where it must say why it stopped.

    ⛔ THE ASSERTION NAMES THE LADDER, NOT JUST "A BREADCRUMB WITH python3 IN IT".
    Measured: the generic empty-`IDLE` breadcrumb ALSO contains the substring
    ``python3``, so a bare-``python3`` parse satisfied every assertion this test
    used to make — including on the bytes before the ladder existed. The pin is
    therefore the ladder's OWN refusal text, and the absence of the generic one:
    that is the difference between "the parse could not run" (the defect) and
    "the parse ran and refused, naming every knob it tried" (the fix).

    ⛔ THE MUTATION IS "REMOVE THE LADDER", NOT "SPELL THE PARSE python3".
    Measured: rewriting only the parse line to `python3 -c` leaves the ladder's
    branch firing first (it is what resolves the interpreter), so the detail is
    byte-identical and this test stays GREEN. The regression this pins is a parse
    with a BARE `python3` and no ladder: then the generic empty-`IDLE` branch
    fires, the ladder text is absent, and the "not the generic branch" assertion
    fails.

    ⛔ THE PAYLOAD TEMP FILE MUST NOT SURVIVE THIS EXIT. The worker deletes it
    after a successful parse, so an early return that forgets to leaves the
    whole Stop payload (last user input included) in ``$TMPDIR`` for every
    event on the one host class this fix exists for. Mutation: drop the
    ``rm -f "$PAYLOAD"`` from the no-interpreter branch — the final assert REDs.
    """
    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    installed = (capture_install.antigravity_home(home) / "hooks"
                 / "tortoise-session-end.sh")
    assert installed.is_file()
    # Point the source record at a missing directory so no checkout resolves,
    # even if the installer wrote a durable source record.
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "hook-src-dir").write_text(
        str(home / "no-checkout"), encoding="utf-8")

    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),          # ⛔ no /usr/bin ⇒ no python3 anywhere
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["/bin/bash", str(installed)],
        input=_stop_payload(_transcript(tmp_path)),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] != "continue"
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "no python3 must leave a breadcrumb, never silence"
    crumb = json.loads(crumbs[0].read_text())
    assert crumb["harness"] == "antigravity"
    assert crumb["kind"] == "install-inert"
    # ⛔ THESE ASSERTIONS ARE THE DISCRIMINATOR, AND BOTH HALVES MATTER. The
    # worker's generic empty-`IDLE` breadcrumb also fires on this host and also
    # contains the word python3, so asserting that would pass with the ladder
    # reverted. The ladder's own branch names every knob it tried ("found no
    # usable python3 on PATH and no Python 3.12+ interpreter from VIRTUAL_ENV,
    # TORTOISE_SRC_DIR, …") — and naming them is the point: the parse needs only
    # stdlib `json`, so "give me a checkout" is not the only remedy.
    assert "found no usable python3 on PATH" in crumb["detail"], crumb["detail"]
    assert "VIRTUAL_ENV" in crumb["detail"], (
        "the no-interpreter breadcrumb must name every knob it tried: "
        + crumb["detail"])
    assert "could not read its stdin payload" not in crumb["detail"], (
        "the ladder's own refusal must fire, not the generic unreadable-payload "
        "branch — the two are different diagnoses: " + crumb["detail"])
    leftovers = sorted(p.name for p in (home / "tmp").glob(
        "tortoise_antigravity_stop.*"))
    assert not leftovers, (
        f"the worker exited without removing its payload temp file: {leftovers}")


def test_an_unusable_interpreter_leaves_a_breadcrumb_not_silence(tmp_path):
    """The other half of the same finding: a `python3` that exists, runs and
    returns no fields (a stub wearing the name — the guard block's
    "EXISTENCE IS NOT USABILITY" shape, or a payload that is not a JSON object)
    used to look like "not idle" and exit 0 silently.

    The worker's empty-`IDLE` branch must fire for this host too, and its
    message must cover the INTERPRETER cause: a breadcrumb that blames the
    payload shape alone sends the user to the wrong file.

    Mutation: drop the empty-`IDLE` branch — exit 0, nothing filed, no
    breadcrumb, RED.
    """
    home = tmp_path / "home"
    home.mkdir()
    bindir = _bare_tool_path(tmp_path / "bin")
    silent = bindir / "python3"
    silent.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    silent.chmod(0o755)
    env = {
        "HOME": str(home),
        "PATH": str(bindir),      # the stub is the ONLY interpreter reachable
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)], input="[]",
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] != "continue"
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "an unusable interpreter must leave a breadcrumb, not silence"
    crumb = json.loads(crumbs[0].read_text())
    assert crumb["kind"] == "install-inert"
    # ⛔ THE CAUSE LIST MUST COVER THE INTERPRETER, INCLUDING THE KNOB THE FILE
    # TELLS OPERATORS TO SET. The breadcrumb also catches a `PYTHON_BIN` that is
    # set but unusable (honoured as-is, never probed), so naming only the
    # payload shape — or only "python3 on PATH" — misdirects that user.
    assert "nothing was filed" in crumb["detail"], crumb["detail"]
    assert "PYTHON_BIN" in crumb["detail"], (
        "the unreadable-payload breadcrumb must name PYTHON_BIN as a possible "
        "cause: " + crumb["detail"])


def test_the_documented_python_bin_override_is_honoured_by_the_parse(tmp_path):
    """#15626 review, finding 3: the parse ladder consulted only paths that
    CONTAIN a checkout, so the file's own documented knob (`PYTHON_BIN`,
    "honoured as-is — never probed") could not supply the parse interpreter —
    the parse needs nothing but stdlib `json` and no checkout at all.

    Bare PATH, no checkout, `PYTHON_BIN` set to a working interpreter: the
    parse must SUCCEED, which is visible as the LATER breadcrumb (the payload
    carries no `transcriptPath`) instead of the no-interpreter one.

    Mutation: drop the `PARSE_PY="${PYTHON_BIN:-}"` term — the worker reports
    "found no usable python3" and REDs here.
    """
    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    installed = (capture_install.antigravity_home(home) / "hooks"
                 / "tortoise-session-end.sh")
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "hook-src-dir").write_text(
        str(home / "no-checkout"), encoding="utf-8")

    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),            # no python3 on PATH
        "PYTHON_BIN": sys.executable,   # …but the operator supplied one
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "hookEventName": "Stop",
        "conversationId": "conv-no-transcript",
        "fullyIdle": True,
    })
    proc = subprocess.run(
        ["/bin/bash", str(installed)], input=payload,
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] != "continue"
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "an inert run must leave a breadcrumb"
    detail = json.loads(crumbs[0].read_text())["detail"]
    assert "transcriptPath" in detail, (
        "PYTHON_BIN was not honoured for the parse — the worker reported the "
        "interpreter failure instead of reaching the transcript check: " + detail)
    assert "no usable python3" not in detail, detail


def test_the_virtual_env_leg_resolves_a_parse_interpreter(tmp_path):
    """The same capability through the third leg: a running virtualenv with no
    `python3` on PATH and no checkout reachable still supplies the parse — the
    parse needs only stdlib `json`, so a venv interpreter is enough.

    Mutation: drop the `[ -n "${VIRTUAL_ENV:-}" ]` leg in the WORKER's parse
    ladder (`session-end.sh`) — the `_tortoise_dir_python` spelling of the same
    idea cannot be the one this test names, because its own `pyvenv.cfg` walk-up
    returns the same interpreter before that leg is reached.
    """
    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    installed = (capture_install.antigravity_home(home) / "hooks"
                 / "tortoise-session-end.sh")
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "hook-src-dir").write_text(
        str(home / "no-checkout"), encoding="utf-8")
    # ⛔ BUILT HERE, NOT BORROWED FROM THE ENVIRONMENT. A venv is exactly
    # `pyvenv.cfg` + `bin/python`, which is what `_tortoise_dir_python` looks for,
    # so the test makes one: a symlink to the (3.12+) interpreter running this
    # suite. The earlier version derived the root from `sys.prefix` (then the
    # repo's `.venv`) and FAILED — not skipped — on any checkout without one,
    # where the product is fine.
    venv_root = tmp_path / "venv"
    (venv_root / "bin").mkdir(parents=True)
    (venv_root / "bin" / "python").symlink_to(sys.executable)
    (venv_root / "pyvenv.cfg").write_text(
        f"home = {Path(sys.executable).parent}\n", encoding="utf-8")

    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),            # no python3 on PATH
        "VIRTUAL_ENV": str(venv_root),
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TMPDIR": str(home / "tmp"),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "hookEventName": "Stop",
        "conversationId": "conv-no-transcript",
        "fullyIdle": True,
    })
    proc = subprocess.run(
        ["/bin/bash", str(installed)], input=payload,
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] != "continue"
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "an inert run must leave a breadcrumb"
    detail = json.loads(crumbs[0].read_text())["detail"]
    assert "transcriptPath" in detail, (
        "VIRTUAL_ENV was not used for the parse — the worker reported the "
        "interpreter failure instead of reaching the transcript check: " + detail)


def test_the_checkout_leg_resolves_a_parse_interpreter(tmp_path):
    """The ladder's LAST leg, and the one a GUI host actually has: no `python3`
    on PATH, no `VIRTUAL_ENV`, but a checkout — `TORTOISE_SRC_DIR` here, the same
    slot `$HOME/.tortoise/hook-src-dir` and `../..` feed — whose `.venv` holds a
    usable interpreter. The parse must succeed.

    Mutation: delete the parse ladder's `for CANDIDATE in …` loop (the one in
    `_worker`; the capture-resolution loop further down is unrelated) — the
    worker reports the no-interpreter failure and REDs here.
    """
    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    installed = (capture_install.antigravity_home(home) / "hooks"
                 / "tortoise-session-end.sh")
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "hook-src-dir").write_text(
        str(home / "no-checkout"), encoding="utf-8")
    checkout = tmp_path / "checkout"
    (checkout / "tortoise").mkdir(parents=True)
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".venv" / "bin" / "python").symlink_to(sys.executable)

    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),            # no python3 on PATH
        "TORTOISE_SRC_DIR": str(checkout),
        "TMPDIR": str(home / "tmp"),
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "hookEventName": "Stop",
        "conversationId": "conv-no-transcript",
        "fullyIdle": True,
    })
    proc = subprocess.run(
        ["/bin/bash", str(installed)], input=payload,
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] != "continue"
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")
    crumbs = list((home / ".tortoise" / "capture-errors").glob("*.json"))
    assert crumbs, "an inert run must leave a breadcrumb"
    detail = json.loads(crumbs[0].read_text())["detail"]
    assert "transcriptPath" in detail, (
        "the checkout leg was not used for the parse — the worker reported the "
        "interpreter failure instead of reaching the transcript check: " + detail)


def test_the_session_start_hook_fires_the_install_probe_and_injects_nothing(
        tmp_path):
    """`SessionStart` output is parsed as JSON, and this half INJECTS nothing —
    so its stdout is the empty injection step list and nothing else.

    #16076 (Slice 2b): the probe also CARRIES its scope. The seam root is the
    directory CONTAINING the hook's `hooks/` dir — `<repo>/.agents` for a
    workspace install, `~/.gemini/config` for a global one — so a global seam
    probes `--scope global` (no `--dir`) and a workspace seam probes
    `--scope workspace --dir <repo>/.agents` (the CLI derives the opaque W-7
    id locally from that root; only the id crosses the wire).

    Mutation: print the probe's output or a diagnostic (or go back to printing
    NOTHING and rely on the client tolerating an empty stdout) — the first
    corrupts the conversation's first turn, the second poses a parse question
    the documented contract does not have to answer.
    """
    home = tmp_path / "home"
    payload = json.dumps({
        "hookEventName": "SessionStart",
        "conversationId": "conv-1",
        "transcriptPath": str(tmp_path / "t.jsonl"),
        "cwd": str(tmp_path),
    })

    # UNCLASSIFIABLE: the checkout's own copy (`tortoise/antigravity-hooks/`)
    # is neither a `.agents` seam nor `$HOME/.gemini/config`, so it keeps the
    # legacy UNSCOPED probe — never claims a machine-wide `global` scope it
    # cannot prove.
    proc, log = _run(START_HOOK, payload, home=home, tmp_path=tmp_path / "g",
                     extra_env={"TORTOISE_INJECT": "0"})
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"injectSteps": []}, (
        f"SessionStart must emit the empty injection list and nothing else: "
        f"{proc.stdout!r}")
    argv = _wait_for_call(log, ["session", "probe"])
    assert argv[:2] == ["session", "probe"], argv
    assert argv[argv.index("--harness") + 1] == "antigravity"
    assert "--scope" not in argv, argv
    assert "--dir" not in argv, argv
    drain_argv = _wait_for_call(log, ["session", "drain"])
    assert "--min-idle-seconds" in drain_argv, drain_argv
    assert drain_argv[drain_argv.index("--min-idle-seconds") + 1] == "900", drain_argv
    assert "--exclude-session-id" in drain_argv, drain_argv
    assert drain_argv[drain_argv.index("--exclude-session-id") + 1] == "conv-1", drain_argv

    # GLOBAL: an installed global seam (`$HOME/.gemini/config/hooks/`) probes
    # `--scope global` and no `--dir`.
    g_hook = home / ".gemini" / "config" / "hooks" / "session-start.sh"
    g_hook.parent.mkdir(parents=True)
    shutil.copy(START_HOOK, g_hook)
    proc_g, log_g = _run(g_hook, payload, home=home, tmp_path=tmp_path / "g2",
                         extra_env={"TORTOISE_INJECT": "0"})
    assert proc_g.returncode == 0, proc_g.stderr
    assert json.loads(proc_g.stdout) == {"injectSteps": []}, (
        f"SessionStart must emit the empty injection list and nothing else: "
        f"{proc_g.stdout!r}")
    argv_g = _wait_for_call(log_g, ["session", "probe"])
    assert argv_g[:2] == ["session", "probe"], argv_g
    assert argv_g[argv_g.index("--scope") + 1] == "global", argv_g
    assert "--dir" not in argv_g, argv_g

    # WORKSPACE: an installed seam under `<repo>/.agents/hooks/` resolves a
    # `.agents` root, so it probes `--scope workspace --dir <repo>/.agents`.
    ws_hook = tmp_path / "wsrepo" / ".agents" / "hooks" / "session-start.sh"
    ws_hook.parent.mkdir(parents=True)
    shutil.copy(START_HOOK, ws_hook)
    proc2, log2 = _run(ws_hook, payload, home=home, tmp_path=tmp_path / "w",
                       extra_env={"TORTOISE_INJECT": "0"})
    assert proc2.returncode == 0, proc2.stderr
    assert json.loads(proc2.stdout) == {"injectSteps": []}, (
        f"SessionStart must emit the empty injection list and nothing else: "
        f"{proc2.stdout!r}")
    argv2 = _wait_for_call(log2, ["session", "probe"])
    assert argv2[:2] == ["session", "probe"], argv2
    assert argv2[argv2.index("--scope") + 1] == "workspace", argv2
    assert argv2[argv2.index("--dir") + 1] == str(ws_hook.parent.parent), argv2


# ── uninstall / drift ─────────────────────────────────────────────────────


def test_a_foreign_hook_at_our_name_survives_a_removal(tmp_path):
    """A hook named `tortoise` that is NOT ours must not be deleted — and the
    removal must not silently leave our scripts behind either.

    Mutation: drop the ownership check in `_remove_capture_registration` — the
    user's own hook definition is deleted by an uninstall it never asked for.
    """
    home = tmp_path / "home"
    root = capture_install.antigravity_home(home)
    root.mkdir(parents=True)
    foreign = {"tortoise": {"Stop": [{"command": "/usr/local/bin/other.sh"}]}}
    (root / "hooks.json").write_text(json.dumps(foreign))

    # The installer APPENDS BESIDE a foreign handler under our hook NAME and
    # leaves it exactly as it was: the name is our container, but the handlers
    # inside an event list are independent entries, so a foreign one is neither
    # replaced nor removed (the same append-never-overwrite rule the event-keyed
    # documents apply per event). An earlier comment here claimed the opposite
    # — that the installer refuses — which the assertions below refute.
    res = install_capture("antigravity", home=home)
    assert res.ok, res.error
    doc = json.loads((root / "hooks.json").read_text())
    assert doc["tortoise"]["Stop"][0] == {"command": "/usr/local/bin/other.sh"}
    assert len(doc["tortoise"]["Stop"]) == 2, doc

    removed = remove_capture("antigravity", home=home)
    assert removed.ok, removed.error
    doc = json.loads((root / "hooks.json").read_text())
    assert doc["tortoise"]["Stop"] == [{"command": "/usr/local/bin/other.sh"}], (
        "only OUR handler is removed; the foreign one survives untouched")


def test_a_disabled_hook_that_also_holds_a_foreign_handler_is_not_switched_on(
        tmp_path):
    """`enabled` belongs to the hook NAME, which a user's own hook can share.

    ⛔ SWITCHING THE DEFINITION ON WOULD START A SCRIPT TORTOISE NEVER WROTE. Our
    merge APPENDS beside a foreign handler (it never replaces one), so the
    ownership question is "is EVERY handler in this container ours?" — and the
    installer must decline, loudly, when it is not. Measured before the guard:
    `install antigravity` flipped a user-disabled hook containing their own
    script to `enabled: true`, so their script started running on the next
    conversation; `--uninstall` then left the key behind.

    Mutation: drop the `_named_container_is_all_ours` gate (re-arm on the named
    shape alone) — the first two asserts RED. ⛔ THE REMOVAL ARM IS NOT THIS
    TEST'S TO KILL: it only runs on `enabled is True`, and this document carries
    `False` throughout, so deleting it changes nothing here (measured). That arm
    is pinned by `test_removal_leaves_the_document_as_it_found_it`, which installs
    over a disabled hook (→ `True`) and asserts the round trip leaves `{}`.
    """
    home = tmp_path / "home"
    root = capture_install.antigravity_home(home)
    root.mkdir(parents=True)
    theirs = {"command": "/usr/local/bin/theirs.sh"}
    (root / "hooks.json").write_text(json.dumps(
        {"tortoise": {"Stop": [theirs], "enabled": False}}))

    res = install_capture("antigravity", home=home)
    assert res.ok, res.error
    doc = json.loads((root / "hooks.json").read_text())
    assert doc["tortoise"]["enabled"] is False, (
        "a hook holding a foreign handler must keep the user's switch OFF")
    assert theirs in doc["tortoise"]["Stop"], "the foreign handler survives"
    assert any("switched off" in a for a in res.actions), (
        "the decline must be reported — 'installed' and 'will run' differ here")

    removed = remove_capture("antigravity", home=home)
    assert removed.ok, removed.error
    doc = json.loads((root / "hooks.json").read_text())
    assert doc["tortoise"]["Stop"] == [theirs], doc
    assert doc["tortoise"]["enabled"] is False, (
        "our removal must not leave the user's flag flipped, nor an `enabled` "
        "key of its own behind")


def test_a_hook_switched_off_is_drift_and_both_repair_paths_re_arm_it(tmp_path):
    """Antigravity can DISABLE a hook without removing it (`"enabled": false`).

    ⛔ PRESENT-BUT-NEVER-RUN IS INVISIBLE TO EVERY OTHER READER: `detect_install`
    finds the command, `registered_commands` reports it, and `session verify`
    fires the script ITSELF and calls the session captured — a false PASS over a
    seam the client will never execute.

    Mutation: drop the `settings-hook-disabled` finding — `hooks status` and
    `session verify` report a disabled seam as current and this REDs. Drop the
    re-enable in `_merge_settings` — `upgrade` reports the fix and leaves the
    flag off, so the finding never converges and this REDs on the second half.
    """
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"]["enabled"] = False
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    kinds = [f.kind for f in hook_install.detect_install(root, "antigravity")]
    assert "settings-hook-disabled" in kinds, kinds

    # `record on` / `install antigravity` is an explicit re-arm request.
    again = install_capture("antigravity", home=home)
    assert again.ok and again.changed
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is True
    assert hook_install.detect_install(root, "antigravity") == []

    # …and the OTHER repair path (`hooks upgrade`) converges too.
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"]["enabled"] = False
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))
    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None
    assert any("re-enabled" in a for a in upgrade.actions), upgrade.actions
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is True
    assert hook_install.detect_install(root, "antigravity") == []


def test_neither_repair_path_switches_on_a_hook_that_holds_a_foreign_handler(
        tmp_path):
    """`enabled` is a property of the hook NAME, so the most natural name for a
    hand-written Antigravity hook (`tortoise`) shares the container ours lives
    in. Switching that definition on starts a script Tortoise never wrote.

    ⛔ BOTH repair paths must decline, because `hooks status` recommends
    `hooks upgrade` as the repair — a gate on one path only means the tool's own
    hint runs the user's script. Measured before this pin: `install` declined and
    `upgrade` switched it on.

    Mutation: drop the `_named_container_is_all_ours` term from
    `_merge_settings` (or from its `rearm_ok`) — `upgrade` flips the flag and the
    first assertion REDs; drop the decline branch and the reported-action
    assertion REDs.
    """
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"] = {
        "Stop": [{"command": "/usr/local/bin/their-own-hook.sh"}],
        "enabled": False,
    }
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None, upgrade.refused
    after = json.loads((root / "hooks.json").read_text())["tortoise"]
    assert after["enabled"] is False, (
        "`hooks upgrade` switched on a definition holding a handler Tortoise "
        "did not write — that starts the user's script")
    assert any("switched off" in a for a in upgrade.actions), (
        f"the decline must be reported, not silent: {upgrade.actions}")
    # The state is reported under its own kind, and that kind is NOT a
    # manual-fix blocker: `upgrade` still RUNS for it (it merges our handlers
    # beside theirs and declines only the re-arm), so the repair recommendation
    # must stay.
    kinds = {f.kind for f in hook_install.detect_install(root, "antigravity")}
    assert "settings-hook-disabled-foreign" in kinds, kinds
    assert not hook_install.is_manual_fix("settings-hook-disabled-foreign"), (
        "a manual-fix kind suppresses the `hooks upgrade` recommendation, "
        "but upgrade is exactly what merges our registration here")

    # The install/`record on` path declines for the same container.
    again = install_capture("antigravity", home=home)
    assert again.ok, again.error
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is False, "install switched on the user's hook"
    assert any("switched off" in a for a in again.actions), again.actions


@pytest.mark.parametrize("compound", [
    "/usr/local/bin/theirs.sh && {hook}",
    "{hook} && /usr/local/bin/theirs.sh",
    "/usr/local/bin/theirs.sh; {hook}",
    "/usr/local/bin/theirs.sh & {hook}",
    "$(/usr/local/bin/theirs.sh) {hook}",
    # ⛔ QUOTING IS NOT INERTITY. bash substitutes inside DOUBLE quotes, so a
    # compound hiding there still starts the user's script — and a scan that
    # skipped every quoted region called this container ours and flipped it on.
    'bash -c "{hook}; /usr/local/bin/theirs.sh"',
    '{hook} "$(/usr/local/bin/theirs.sh)"',
    '{hook} "`/usr/local/bin/theirs.sh`"',
    # Process substitution is a command too, and needs no quotes.
    "<(/usr/local/bin/theirs.sh) {hook}",
    # ⛔ SUBSTITUTION IS NOT OWN-TOKEN: `_split_command` glues `$(` to its
    # neighbour when it does not start the token, and `${…}` arrives atomic, so
    # a token-EQUALITY test certifies every one of these as ours.
    "{hook} x=$(/usr/local/bin/theirs.sh)",
    "x=$(/usr/local/bin/theirs.sh) {hook}",
    "{hook} --tag=$(/usr/local/bin/theirs.sh)",
    "{hook} ${{UNSET:-$(/usr/local/bin/theirs.sh)}}",
    "{hook} ${{X:-`/usr/local/bin/theirs.sh`}}",
    # ⛔ A SHELL'S `-c` FLAG IS NOT ALWAYS ADJACENT TO THE SHELL WORD. Options sit
    # between them (`bash -e -c`, `bash --norc -c`) and a launcher may precede
    # (`env bash -e -c`); an index lookback certified every one of these.
    'bash -e -c "{hook}; /usr/local/bin/theirs.sh"',
    'env bash --norc -c "{hook}; /usr/local/bin/theirs.sh"',
    # ⛔ ARITHMETIC SUBSTITUTES, and the tokenizer drops the expansion — so a
    # token-level test cannot see `$(…)` hidden inside it.
    "{hook} $(( $(/usr/local/bin/theirs.sh) ))",
    # ⛔ A REDIRECT DOES NOT TURN `&` INTO A DESCRIPTOR DUP. The exception for
    # `2>&1` must be an EXACT operator: a PREFIX match also covers `>/dev/null`
    # and certifies this background chain as ours.
    "{hook} >/dev/null & /usr/local/bin/theirs.sh",
    "{hook} 2>err & /usr/local/bin/theirs.sh",
    # ⛔ THE SHELL WORD MAY BE QUOTED: `_as_launcher` accepts `'/bin/bash' -c`.
    '"bash" -c "{hook}; /usr/local/bin/theirs.sh"',
    # ⛔ A CLUSTERED `-c` IS A COMMAND STRING TOO (`-ec` is the ordinary
    # "errexit + command" spelling); an enumerated set missed it.
    'bash -ec "{hook}; /usr/local/bin/theirs.sh"',
    # ⛔ `eval` RE-PARSES its arguments, so a QUOTED separator after it is live,
    # and `$'…'` (ANSI-C quoting) can encode a separator invisibly.
    "eval {hook} ';' /usr/local/bin/theirs.sh",
    "eval {hook} $'\\n' /usr/local/bin/theirs.sh",
])
def test_a_compound_handler_is_never_treated_as_ours(tmp_path, compound):
    """`_invokes_script` answers "does this line EXECUTE our hook" — so a line
    that runs the user's script AND ours satisfies it. Switching that definition
    on starts their script, which is the harm the ownership gate exists to stop.

    A compound line is therefore "cannot tell" and resolves to leaving the hook
    alone (the same doctrine as the guard block). Mutation: drop the
    separator/chaining test in `_named_container_is_all_ours` — every case here
    flips `enabled` to true and REDs.
    """
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    ours = str(root / "hooks" / "tortoise-session-end.sh")
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"] = {
        "Stop": [{"command": compound.format(hook=ours)}],
        "enabled": False,
    }
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None, upgrade.refused
    after = json.loads((root / "hooks.json").read_text())["tortoise"]
    assert after["enabled"] is False, (
        f"a compound handler was treated as ours and switched on: {compound}")


def test_a_quoted_argument_on_our_handler_is_still_ours(tmp_path):
    """The mirror of the chaining test, and the direction it got wrong first: a
    QUOTED ARGUMENT executes nothing, so a handler that runs our hook and passes
    it an argument containing `&` is OURS — refusing it would leave a legitimate
    registration impossible to re-arm while `hooks status` claimed a foreign
    handler that does not exist.

    Mutation: apply the chaining-character test to EVERY quoted span (drop the
    "is this a shell `-c` string?" condition) — this declines and REDs.
    """
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    ours = str(root / "hooks" / "tortoise-session-end.sh")
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"]["Stop"] = [{"command": f"'{ours}' --flag \"a & b; c\""}]
    # …and a descriptor dup is not a chain: `2>&1` runs nothing.
    doc["tortoise"]["SessionStart"] = [{"command": f"{ours} 2>&1"}]
    doc["tortoise"]["PreToolUse"] = [{"command": f"{ours} 1>&2"}]
    doc["tortoise"]["Notification"] = [{"command": f"{ours} 3>&1"}]
    doc["tortoise"]["enabled"] = False
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    kinds = {f.kind for f in hook_install.detect_install(root, "antigravity")}
    assert "settings-hook-disabled" in kinds, (
        "a quoted ARGUMENT was read as chaining, so our own handler was "
        f"called foreign: {sorted(kinds)}")
    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None, upgrade.refused
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is True, (
        "a repairable drift could never converge because of a quoted "
        f"argument: {upgrade.actions}")


def test_a_quoted_hook_path_with_a_shell_metacharacter_is_still_ours(tmp_path):
    """A root like ``/Volumes/Work & Play/…`` makes our own registered command a
    ``shlex.quote``'d path with ``&`` INSIDE the quotes. The chaining test must
    be quote-aware, or it reads our own registration as compound: the hook can
    then never be re-armed on ANY path (a permanently inert seam) while the
    finding claims a foreign handler that does not exist.

    Mutation: test the raw string for ``&``/``;``/``|`` instead of scanning
    outside quotes — `_named_container_is_all_ours` says False, upgrade
    declines, and both assertions RED.
    """
    home = tmp_path / "Work & Play" / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    doc = json.loads((root / "hooks.json").read_text())
    command = doc["tortoise"]["Stop"][0]["command"]
    assert "&" in command, (
        "this test needs the metacharacter inside the registered command — "
        f"the installer's quoting changed: {command!r}")
    doc["tortoise"]["enabled"] = False
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    kinds = {f.kind for f in hook_install.detect_install(root, "antigravity")}
    assert "settings-hook-disabled" in kinds, (
        "our own (quoted) registration was classified as foreign: "
        f"{sorted(kinds)}")
    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None, upgrade.refused
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is True, (
        "a repairable drift in a root containing `&` was left inert forever: "
        f"{upgrade.actions}")


@pytest.mark.parametrize("foreign_command", [
    # ⛔ ``absolute_command`` runs the handler from the AGENT's cwd, NOT the
    # install root. A relative or ``$VAR``-prefixed command therefore resolves
    # against a directory the ownership gate cannot know — bash runs the script
    # at THAT path, not the install's — so the gate must decline it. Certifying
    # it flipped `enabled` and started a script at a path the predicate could
    # not prove was ours (review finding, fixed by `require_absolute`).
    "hooks/tortoise-session-end.sh",
    "$PWD/hooks/tortoise-session-end.sh",
    "${PWD}/hooks/tortoise-session-end.sh",
    "$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh",
])
def test_a_relative_or_variable_command_is_never_certified_ours(
        tmp_path, foreign_command):
    """A relative/``$VAR`` command must not be certified "ours" on an
    absolute-command layout.

    The command is parked under a NON-``layout.scripts`` event (`SessionEnd`),
    so the merge loop never rewrites it to our absolute path: it survives both
    repair paths, and the ownership predicate is the ONLY thing standing between
    the gate and a foreign script.

    Mutation: drop the `require_absolute` term from `_named_container_is_all_ours`
    — the predicate certifies the command, both repair paths flip `enabled`,
    and the first two assertions RED.
    """
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    ours_end = str(root / "hooks" / "tortoise-session-end.sh")
    ours_start = str(root / "hooks" / "tortoise-session-start.sh")
    doc = json.loads((root / "hooks.json").read_text())
    doc["tortoise"] = {
        "Stop": [{"type": "command", "command": ours_end}],
        "SessionStart": [{"type": "command", "command": ours_start}],
        "SessionEnd": [{"type": "command", "command": foreign_command}],
        "enabled": False,
    }
    (root / "hooks.json").write_text(json.dumps(doc, indent=2))

    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None, upgrade.refused
    after = json.loads((root / "hooks.json").read_text())["tortoise"]
    assert after["enabled"] is False, (
        f"`hooks upgrade` switched on a command that resolves elsewhere: "
        f"{foreign_command!r}")
    assert after["SessionEnd"][0]["command"] == foreign_command, (
        "the foreign command must survive the repair — the predicate, not the "
        "merge loop, is what this test pins")

    again = install_capture("antigravity", home=home)
    assert again.ok, again.error
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is False, (
        f"`install antigravity` switched on a command that resolves elsewhere: "
        f"{foreign_command!r}")
    assert any("switched off" in a for a in again.actions), again.actions


@pytest.mark.parametrize("generation", [3, 4, 5])
def test_turn_recall_upgrade_distinguishes_legacy_from_removal(tmp_path, generation):
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    hooks = root / "hooks"
    turn = hooks / "volunteer-turn.sh"
    turn.unlink()
    settings = root / "hooks.json"
    doc = json.loads(settings.read_text())
    del doc["tortoise"]["PreInvocation"]
    settings.write_text(json.dumps(doc))
    for name in ("tortoise-session-start.sh", "tortoise-session-end.sh"):
        (hooks / name).write_text(f"#!/bin/bash\n# tortoise-hook-version: {generation}\n")

    findings = hook_install.detect_install(root, "antigravity")
    assert any(f.kind == "stale-script" and f.script == "tortoise-session-start.sh"
               and f"tortoise-hook-version {generation}" in f.detail for f in findings)
    legacy = generation == 3
    assert any(f.kind == "missing-script" and f.script == turn.name
               for f in findings) == legacy
    assert any(f.kind == "missing-hook-entry" and f.event == "PreInvocation"
               for f in findings) == legacy
    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None
    assert turn.is_file() == legacy
    assert ("PreInvocation" in json.loads(settings.read_text())["tortoise"]) == legacy
    assert hook_install.detect_install(root, "antigravity") == []


def _seed_legacy_antigravity(tmp_path):
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    hooks = root / "hooks"
    (hooks / "volunteer-turn.sh").unlink()
    settings = root / "hooks.json"
    doc = json.loads(settings.read_text())
    del doc["tortoise"]["PreInvocation"]
    settings.write_text(json.dumps(doc))
    for name in ("tortoise-session-start.sh", "tortoise-session-end.sh"):
        (hooks / name).write_text("#!/bin/bash\n# tortoise-hook-version: 3\n")
    return home, root, hooks, settings


def test_record_on_migrates_a_legacy_antigravity_install(tmp_path):
    """#17774 review: rewriting the generation-3 SessionStart marker while
    skipping the turn script erased the only positive legacy evidence, so
    `hooks status` read clean and `hooks upgrade` became a no-op."""
    home, root, hooks, settings = _seed_legacy_antigravity(tmp_path)
    res = install_capture("antigravity", home=home, introduce_read_seam=False)
    assert res.ok, res.error
    assert (hooks / "volunteer-turn.sh").is_file()
    assert "PreInvocation" in json.loads(settings.read_text())["tortoise"]
    assert hook_install.detect_install(root, "antigravity") == []


def test_legacy_turn_script_is_written_before_the_session_start_marker(
        tmp_path, monkeypatch):
    """Interrupting an upgrade between the two script writes must leave the
    turn script present and the legacy marker intact, so the retry completes
    the migration instead of stranding it."""
    _home, root, hooks, _settings = _seed_legacy_antigravity(tmp_path)
    real_copy = hook_install._atomic_copy

    def fail_on_marker(src, dst, mode):
        if dst.name == "tortoise-session-start.sh":
            raise OSError("simulated interruption")
        return real_copy(src, dst, mode)

    monkeypatch.setattr(hook_install, "_atomic_copy", fail_on_marker)
    partial = hook_install.upgrade_install(root, "antigravity")
    assert partial.refused is not None and "mid-write" in partial.refused
    assert (hooks / "volunteer-turn.sh").is_file()
    assert hook_install.read_hook_version(
        hooks / "tortoise-session-start.sh") == 3

    monkeypatch.setattr(hook_install, "_atomic_copy", real_copy)
    retry = hook_install.upgrade_install(root, "antigravity")
    assert retry.refused is None, retry.refused
    assert hook_install.detect_install(root, "antigravity") == []


def test_install_then_status_is_clean_and_upgrade_is_a_no_op(tmp_path):
    """The installer produces state the drift detector calls current, and the
    repair path changes nothing — the layout-registry contract every sibling
    seam is held to."""
    home = tmp_path / "home"
    assert install_capture("antigravity", home=home).ok
    root = capture_install.antigravity_home(home)
    assert hook_install.detect_install(root, "antigravity") == []
    upgrade = hook_install.upgrade_install(root, "antigravity")
    assert upgrade.refused is None and upgrade.actions == [], upgrade.actions
    assert install_capture("antigravity", home=home).changed is False


def test_removal_leaves_the_document_as_it_found_it(tmp_path):
    """A round trip must not leave an empty `"tortoise": {}` behind — a named
    hook with no events is a definition we never wrote.

    ⛔ AND IT MUST NOT LEAVE `{"tortoise": {"enabled": true}}` EITHER. `install`
    re-arms a disabled hook, so that key is OURS after a write; keeping it means
    the removal leaves a definition we created, and — measured — leaves a user's
    deliberate `enabled: false` flipped ON after an install/uninstall cycle they
    expected to be a no-op. Mutation: count `enabled` as content when deciding
    whether to drop the container; this REDs on the second half.
    """
    home = tmp_path / "home"
    root = capture_install.antigravity_home(home)
    root.mkdir(parents=True)
    # The state `install`'s re-arm exists for: our hook present but switched off.
    (root / "hooks.json").write_text(json.dumps(
        {"tortoise": {"Stop": [], "SessionStart": [], "enabled": False}}))

    assert install_capture("antigravity", home=home).ok
    assert json.loads((root / "hooks.json").read_text())["tortoise"][
        "enabled"] is True, "the install must re-arm the hook it owns"

    assert remove_capture("antigravity", home=home).ok
    # #15816/#15820 decoupling: `record off` removes Stop capture only and
    # leaves SessionStart + PreInvocation memory injection intact.
    after_record_off = json.loads((root / "hooks.json").read_text())
    assert "Stop" not in after_record_off.get("tortoise", {})
    assert "SessionStart" in after_record_off.get("tortoise", {})
    assert "PreInvocation" in after_record_off.get("tortoise", {})

    # Full uninstall removes capture + inject hooks and leaves hooks.json empty.
    assert remove_capture("antigravity", home=home, include_inject=True).ok
    assert json.loads((root / "hooks.json").read_text()) == {}, (
        "the full uninstall round trip must not leave an `enabled` flag we wrote behind")


# ── the parser ────────────────────────────────────────────────────────────


def test_the_parser_reads_the_union_of_the_sibling_shapes(tmp_path):
    """`parse_antigravity` is TOLERANT on purpose: the live record shape is
    known and read first (#16011 / #16012), and it still accepts the shapes the
    sibling parsers already read, skipping everything else.

    Mutation: tighten it to one shape — a real Antigravity transcript of the
    other shape then parses to 0 turns and every capture silently files nothing.
    """
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join([
        json.dumps({"role": "user", "content": "flat string content"}),
        json.dumps({"message": {"role": "assistant",
                                "content": [{"type": "text",
                                             "text": "nested parts"}]}}),
        json.dumps({"type": "message",
                    "message": {"role": "user", "content": "pi shape"}}),
        json.dumps({"type": "tool_call", "name": "run_command"}),
        json.dumps({"role": "system", "content": "noise"}),
        "{not json",
        "",
    ]), encoding="utf-8")
    turns = parse_antigravity(path)
    assert turns == [
        {"role": "user", "content": "flat string content"},
        {"role": "assistant", "content": "nested parts"},
        {"role": "user", "content": "pi shape"},
    ]


def test_the_parser_reads_live_antigravity_transcript_shape(tmp_path):
    """Live Antigravity `transcript.jsonl` records use `type` (`USER_INPUT` and
    `PLANNER_RESPONSE`) rather than `role` (#16011). Tool-only
    `PLANNER_RESPONSE` steps (`content: null` or omitted) and `GENERIC` /
    `SYSTEM_MESSAGE` / `CHECKPOINT` records must be skipped.
    """
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "USER_INPUT", "content": "How should we proceed?",
                    "source": "USER_EXPLICIT", "step_index": 0}),
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "hook context",
                    "source": "SYSTEM", "step_index": 1}),
        json.dumps({"type": "PLANNER_RESPONSE", "content": None,
                    "thinking": "checking", "tool_calls": [{"name": "read_file"}],
                    "source": "MODEL", "step_index": 2}),
        json.dumps({"type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "run_command"}],
                    "source": "MODEL", "step_index": 3}),
        json.dumps({"type": "GENERIC", "content": "tool output",
                    "source": "MODEL", "step_index": 4}),
        json.dumps({"type": "CHECKPOINT", "content": "checkpoint",
                    "source": "SYSTEM", "step_index": 5}),
        json.dumps({"type": "PLANNER_RESPONSE",
                    "content": "Here is the verified plan.",
                    "source": "MODEL", "step_index": 6}),
    ]), encoding="utf-8")
    expected = [
        {"role": "user", "content": "How should we proceed?"},
        {"role": "assistant", "content": "Here is the verified plan."},
    ]
    assert parse_antigravity(path) == expected
    assert parse_transcript(path, "antigravity") == expected


def test_the_parser_is_reachable_through_the_harness_dispatcher(tmp_path):
    """`sessions import --harness antigravity` resolves through
    `parse_transcript` — the dispatcher the hook shells out to. A parser that
    exists but is not registered makes the hook fail on every session."""
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n")
    assert parse_transcript(path, "antigravity") == [
        {"role": "user", "content": "hi"}]


def test_an_unreadable_transcript_is_a_named_failure(tmp_path):
    for name in ("nope.jsonl", "transcript.jsonl"):
        with pytest.raises(ValueError) as excinfo:
            parse_antigravity(tmp_path / name)
        assert "cannot read session file" in str(excinfo.value)


def test_the_parser_unwraps_the_user_request_envelope(tmp_path):
    """#16033: live `USER_INPUT.content` is an envelope, not the prompt. The
    user's actual words are the `<USER_REQUEST>` body; `<ADDITIONAL_METADATA>`
    and `<USER_SETTINGS_CHANGE>` blocks are scaffold and must be dropped, a
    metadata/settings-only turn has no prompt and is dropped, and a literal
    `<USER_REQUEST>` the user typed inside plain prose must survive.
    """
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "USER_INPUT",
                    "content":
                        "<USER_REQUEST>How should we proceed?</USER_REQUEST>"
                        "<ADDITIONAL_METADATA>env</ADDITIONAL_METADATA>"
                        "<USER_SETTINGS_CHANGE>theme</USER_SETTINGS_CHANGE>"}),
        json.dumps({"type": "USER_INPUT",
                    "content":
                        "<ADDITIONAL_METADATA>env</ADDITIONAL_METADATA>"
                        "<USER_SETTINGS_CHANGE>theme</USER_SETTINGS_CHANGE>"}),
        json.dumps({"type": "USER_INPUT",
                    "content":
                        "<ADDITIONAL_METADATA>env</ADDITIONAL_METADATA>\n"
                        "  <USER_SETTINGS_CHANGE>theme</USER_SETTINGS_CHANGE>"}),
        json.dumps({"type": "USER_INPUT",
                    "content": "explain the literal <USER_REQUEST> tag please"}),
        json.dumps({"type": "PLANNER_RESPONSE",
                    "content": "Here is the plan."}),
    ]), encoding="utf-8")
    assert parse_antigravity(path) == [
        {"role": "user", "content": "How should we proceed?"},
        {"role": "user",
         "content": "explain the literal <USER_REQUEST> tag please"},
        {"role": "assistant", "content": "Here is the plan."},
    ]


def test_the_parser_prefers_the_full_sibling_transcript(tmp_path, caplog):
    """#16033: the hook payload names the COMPACT `transcript.jsonl`, whose
    long content is clipped and flagged in `truncated_fields`. When a readable
    sibling `transcript_full.jsonl` exists it is read first — full text, no
    truncation notice. If `transcript_full.jsonl` is unreadable or invalid
    UTF-8, a warning naming it is logged and parsing falls back cleanly to
    compact `transcript.jsonl`.
    """
    compact = tmp_path / "transcript.jsonl"
    full = tmp_path / "transcript_full.jsonl"
    compact_text = json.dumps({
        "type": "USER_INPUT",
        "content": "<USER_REQUEST>clipped mid-sent</USER_REQUEST>",
        "truncated_fields": ["content"],
    }) + "\n"
    compact.write_text(compact_text, encoding="utf-8")
    full.write_text(json.dumps({
        "type": "USER_INPUT",
        "content": "<USER_REQUEST>the complete user prompt</USER_REQUEST>",
    }) + "\n", encoding="utf-8")
    assert parse_antigravity(compact) == [
        {"role": "user", "content": "the complete user prompt"},
    ]

    # A missing named compact `transcript.jsonl` is STILL a named failure,
    # even while the readable `transcript_full.jsonl` sibling exists.
    compact.unlink()
    with pytest.raises(ValueError) as excinfo:
        parse_antigravity(compact)
    assert "cannot read session file" in str(excinfo.value)

    # Corrupt (invalid UTF-8) `transcript_full.jsonl` warns and falls back to compact.
    compact.write_text(compact_text, encoding="utf-8")
    full.write_bytes(b"\xff\xfe\xfd")
    with caplog.at_level(logging.WARNING, logger="tortoise.session_import"):
        turns = parse_antigravity(compact)
    assert turns == [
        {"role": "user",
         "content": ("clipped mid-sent\n[truncated in compact transcript.jsonl; "
                     "sibling transcript_full.jsonl unavailable]")},
    ]
    assert any(str(full) in rec.getMessage() for rec in caplog.records), (
        caplog.records)


def test_the_parser_surfaces_truncated_content_without_a_full_sibling(
        tmp_path, caplog):
    """#16033: when only the COMPACT `transcript.jsonl` exists, a kept record
    whose `truncated_fields` names `content` is filed with an explicit notice
    and a warning — never silently as if complete.
    """
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "USER_INPUT",
                    "content": "<USER_REQUEST>clipped mid-sent</USER_REQUEST>",
                    "truncated_fields": ["content"]}),
        json.dumps({"type": "PLANNER_RESPONSE",
                    "content": "a full assistant reply"}),
    ]), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="tortoise.session_import"):
        turns = parse_antigravity(path)
    assert turns == [
        {"role": "user",
         "content": ("clipped mid-sent\n[truncated in compact transcript.jsonl; "
                     "sibling transcript_full.jsonl unavailable]")},
        {"role": "assistant", "content": "a full assistant reply"},
    ]
    assert any("truncated content" in rec.getMessage()
               for rec in caplog.records), caplog.records


def test_the_cli_dry_run_uninstall_claims_nothing(tmp_path):
    """`install antigravity --uninstall --dry-run` must not say the removal
    happened: `changed` keeps its WOULD-CHANGE meaning under `--dry-run`
    (`InstallResult`'s contract), so the outcome sentence is a claim about a
    write that did not occur — the same over-claim the install arm and
    `record`'s dry-run arm already refuse (#3808 R13).

    Mutation: gate the sentence only on `changed`; the dry run prints "the
    tortoise_* tools and the capture hooks are removed" while both scripts and
    hooks.json are untouched, and this REDs.
    """
    import os as _os
    home = tmp_path / "home"
    env = {**_os.environ, "HOME": str(home),
           "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    argv = ["python3", "-m", "tortoise", "install", "antigravity",
            "--dir", str(tmp_path / "proj")]
    subprocess.run(argv, env=env, capture_output=True, text=True, timeout=180,
                   cwd=str(REPO_ROOT))
    root = capture_install.antigravity_home(home)
    assert (root / "hooks").exists(), "the setup install did not land"

    dry = subprocess.run([*argv, "--uninstall", "--dry-run"], env=env,
                         capture_output=True, text=True, timeout=180,
                         cwd=str(REPO_ROOT))
    assert dry.returncode == 0, dry.stderr
    assert "capture hooks are removed" not in dry.stdout, (
        f"a dry run claimed the removal: {dry.stdout}")
    assert "dry run" in dry.stdout
    # …and NOTHING was removed.
    assert (root / "hooks" / "tortoise-session-end.sh").is_file()
    assert "tortoise" in json.loads((root / "hooks.json").read_text())


def test_the_session_verify_probe_drives_this_harness_end_to_end(tmp_path):
    """`session_verify` grew three Antigravity branches (headless-firable, the
    capture event, the probe payload and the probe transcript) and nothing
    exercised them: only the generic dict-coverage invariant touched the wiring,
    so a probe payload carrying the wrong field names — the exact shape this
    seam's `Stop` parser reads — would have shipped silently.

    ⛔ WHY THIS MATTERS MORE HERE THAN FOR THE SIBLINGS. The real `Stop` payload
    is UNVERIFIED (#15607 unknown 3). The verifier's payload is the only
    machine-checked statement of what we BELIEVE that payload to be; if it is
    wrong, `tortoise session verify` fires the hook with fields Antigravity never
    sends and reports the seam broken — or captures nothing and blames the
    install. So the assertion is the whole chain: the verifier's payload → the
    INSTALLED hook → the argv `sessions import` receives, including the
    transcript the verifier wrote and the conversation id it invented.

    Mutation: give `_probe_payload("antigravity")` the snake_case names the other
    seams use (`transcript_path`) — the hook finds no `transcriptPath`, the
    capture step never runs, and this REDs; make `_write_probe_transcript` emit
    another seam's record shape — `parse_antigravity` returns 0 turns and the
    parse assertion REDs.
    """
    import tortoise.session_verify as sv

    home = tmp_path / "home"
    install = install_capture("antigravity", home=home)
    assert install.ok, install.error
    root = capture_install.antigravity_home(home)
    assert sv.HEADLESS_FIRABLE["antigravity"] is True
    assert sv._CAPTURE_EVENT["antigravity"] == "Stop"

    transcript = sv._write_probe_transcript("antigravity", tmp_path / "probe")
    payload = sv._probe_payload("antigravity", "verify-1", transcript, root)
    # The field names the verifier writes must be the ones the hook reads.
    assert payload["transcriptPath"] == str(transcript)
    assert payload["conversationId"] == "verify-1"
    assert payload["hookEventName"] == "Stop"
    assert payload["fullyIdle"] is True

    # The verifier's transcript must parse with OUR parser, or a healthy seam
    # would be reported as "0 turns".
    from tortoise.session_import.parsers import parse_antigravity
    raw_records = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r.get("type") for r in raw_records] == ["USER_INPUT", "PLANNER_RESPONSE"], (
        "the verifier's probe transcript must emit Antigravity's live USER_INPUT/PLANNER_RESPONSE schema (#16022)")
    assert len(parse_antigravity(transcript)) == 2, (
        "the verifier's probe transcript must be a shape parse_antigravity reads")

    # …and the installed hook must turn that payload into that capture call.
    assert sv._registered_capture_command("antigravity", root), (
        "the installed seam registers no capture command")
    proc, log = _run(STOP_HOOK, json.dumps(payload), home=home,
                     tmp_path=tmp_path)
    assert proc.returncode == 0, proc.stderr
    _wait_for(log, "DONE")
    argv = log.read_text().split()
    assert argv[:2] == ["session", "capture"], argv
    assert argv[argv.index("--file") + 1] == str(transcript), argv
    assert argv[argv.index("--harness") + 1] == "antigravity", argv
    assert argv[argv.index("--session-id") + 1] == "verify-1", argv


def test_workspace_scoped_hooks_install_and_remove_without_touching_global(tmp_path):
    """#16017: `--scope workspace` installs Antigravity hooks ONLY under
    `<repo>/.agents/hooks.json` and leaves `~/.gemini/config/` untouched.
    """
    home = tmp_path / "home"
    repo = tmp_path / "marketing-repo"
    repo.mkdir()
    global_root = capture_install.antigravity_home(home)
    ws_root = capture_install.antigravity_workspace_root(repo)

    res = install_capture("antigravity", root=repo, home=home, scope="workspace")
    assert res.ok and res.changed, res
    assert (ws_root / "hooks.json").is_file()
    assert (ws_root / "hooks" / "tortoise-session-end.sh").is_file()
    assert (ws_root / "hooks" / "tortoise-session-start.sh").is_file()
    assert not (global_root / "hooks.json").exists(), (
        "workspace-scoped install must not touch ~/.gemini/config/hooks.json")

    # Install a separate global hook and verify workspace removal leaves it intact.
    g_res = install_capture("antigravity", home=home, scope="global")
    assert g_res.ok and g_res.changed, g_res
    assert (global_root / "hooks.json").is_file()

    removed = remove_capture("antigravity", root=repo, home=home, scope="workspace")
    assert removed.ok and removed.changed, removed
    assert not (ws_root / "hooks" / "tortoise-session-end.sh").exists()
    assert (global_root / "hooks" / "tortoise-session-end.sh").is_file(), (
        "workspace removal must not touch global ~/.gemini/config hooks")


def test_cli_install_and_record_antigravity_workspace_scope(tmp_path):
    """#16017: `tortoise install antigravity --scope workspace --dir <repo>` and
    `tortoise record on|off --harness antigravity --scope workspace --dir <repo>`
    scope BOTH MCP config and hooks to `<repo>/.agents/` and report scope clearly.
    """
    import os
    import sys

    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "marketing-repo"
    repo.mkdir()
    env = {**os.environ, "HOME": str(home), "TORTOISE_CAPTURE": "1"}

    # 1. `tortoise install antigravity --scope workspace --dir <repo>`
    p_install = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "antigravity",
         "--scope", "workspace", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_install.returncode == 0, p_install.stderr + p_install.stdout
    assert (repo / ".agents" / "mcp_config.json").is_file()
    assert (repo / ".agents" / "hooks.json").is_file()
    assert not (home / ".gemini" / "config" / "mcp_config.json").exists()
    assert not (home / ".gemini" / "config" / "hooks.json").exists()
    assert "workspace only" in p_install.stdout.lower()

    # 2. `tortoise record off --harness antigravity --scope workspace --dir <repo>`
    p_off = subprocess.run(
        [sys.executable, "-m", "tortoise", "record", "off",
         "--harness", "antigravity", "--scope", "workspace", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_off.returncode == 0, p_off.stderr + p_off.stdout
    assert not (repo / ".agents" / "hooks" / "tortoise-session-end.sh").exists()
    assert (repo / ".agents" / "mcp_config.json").is_file(), (
        "`record off` must leave workspace MCP config intact")

    # 3. `tortoise record on --harness antigravity --scope workspace --dir <repo>`
    p_on = subprocess.run(
        [sys.executable, "-m", "tortoise", "record", "on",
         "--harness", "antigravity", "--scope", "workspace", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_on.returncode == 0, p_on.stderr + p_on.stdout
    assert (repo / ".agents" / "hooks" / "tortoise-session-end.sh").is_file()
    assert "scoped to this repository only" in p_on.stdout.lower()

    # 4. `tortoise install antigravity --uninstall --scope workspace --dir <repo>`
    p_un = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "antigravity",
         "--uninstall", "--scope", "workspace", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_un.returncode == 0, p_un.stderr + p_un.stdout
    assert not (repo / ".agents" / "hooks" / "tortoise-session-end.sh").exists()

    # 5. Global install clarifies current-OS-user-only scope (never admin/other users)
    p_global = subprocess.run(
        [sys.executable, "-m", "tortoise", "record", "on",
         "--harness", "antigravity"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_global.returncode == 0, p_global.stderr + p_global.stdout
    assert "current os user" in p_global.stdout.lower()


def test_the_workspace_readers_resolve_the_same_root_the_installer_wrote(tmp_path):
    """#16017: `hooks status|upgrade --dir <repo>` and `session verify --dir`
    resolve the seam at `<repo>/.agents`, the root the workspace install wrote.

    Resolved to `<repo>` itself, `hooks upgrade --dir <repo>` wrote a
    `<repo>/hooks.json` + `<repo>/hooks/` pair Antigravity never reads, printed
    `✅ … upgraded.`, and left the real `.agents` seam stale — a success message
    over a silent no-capture.
    """
    from tortoise.session_verify import resolve_install_root

    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "marketing-repo"
    repo.mkdir()
    env = {**os.environ, "HOME": str(home)}
    ws_root = capture_install.antigravity_workspace_root(repo)

    assert install_capture("antigravity", root=repo, home=home,
                           scope="workspace").ok
    assert resolve_install_root("antigravity", home=home,
                               install_dir=repo) == ws_root

    p_status = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "status",
         "--harness", "antigravity", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_status.returncode == 0, p_status.stderr + p_status.stdout
    assert "missing" not in p_status.stdout.lower(), p_status.stdout

    p_up = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade",
         "--harness", "antigravity", "--dir", str(repo)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_up.returncode == 0, p_up.stderr + p_up.stdout
    # NO litter beside the seam: `<repo>/hooks.json` + `<repo>/hooks/` is a
    # path Antigravity never reads, written into the user's git working tree.
    assert not (repo / "hooks.json").exists(), p_up.stdout
    assert not (repo / "hooks").exists(), p_up.stdout
    assert (ws_root / "hooks.json").is_file()


def test_a_scoped_toggle_sends_scoped_probes_with_an_opaque_workspace_id(
        tmp_path, monkeypatch):
    """#16076 (Slice 2b): the probe now CARRIES its scope, so a workspace
    toggle no longer suppresses `off` (#16054) and no longer claims a
    machine-wide stop. Each direction sends a SCOPED probe — `workspace` with
    the opaque W-7 ``ws_<16-hex>`` id (derived, never a raw path), `global`
    with none — and the server evaluates the stop atomically against the
    recorded scopes.

    The endpoint is install TELEMETRY (`install_probe_<h>` / `record_off_<h>`
    plus `probe_scopes` on the org's onboarding row), so `on` is true of this
    machine whatever the scope; `off` is now PROVABLE per scope because the
    server knows which workspace rows exist and stamps `record_off_<h>` only
    when both `global` and `workspaces` are empty (#16054 reviews; residual
    closed by #16076).
    """
    import re
    from types import SimpleNamespace

    import tortoise.__main__ as cli

    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    calls: list[tuple[str, bool, object, object]] = []
    monkeypatch.setattr(
        cli, "_post_install_probe",
        lambda harness, *, active, scope=None, workspace_id=None:
            calls.append((harness, active, scope, workspace_id)))
    ws_id = re.compile(r"ws_[0-9a-f]{16}$")

    # `on` workspace: scope + the opaque workspace id (never a raw path).
    assert cli.main(["record", "on", "--harness", "antigravity",
                     "--scope", "workspace", "--dir", str(repo)]) == 0
    assert len(calls) == 1, calls
    assert calls[0][:3] == ("antigravity", True, "workspace"), calls
    assert ws_id.match(calls[0][3]), calls
    assert str(repo) not in calls[0][3], calls

    # `off` workspace now SENDS the scoped stop (it used to be suppressed).
    assert cli.main(["record", "off", "--harness", "antigravity",
                     "--scope", "workspace", "--dir", str(repo)]) == 0
    assert calls[-1][:3] == ("antigravity", False, "workspace"), calls
    assert ws_id.match(calls[-1][3]), calls

    # `on` global: scope only, no workspace id.
    assert cli.main(["record", "on", "--harness", "antigravity",
                     "--scope", "global"]) == 0
    assert calls[-1][:3] == ("antigravity", True, "global"), calls
    assert calls[-1][3] is None, calls

    # `off` (default global): scope global, no workspace id.
    assert cli.main(["record", "off", "--harness", "antigravity"]) == 0
    assert calls[-1][:3] == ("antigravity", False, "global"), calls
    assert calls[-1][3] is None, calls

    # `install antigravity --uninstall` emits a scoped active=False probe per
    # hook root it ACTUALLY removed.
    assert cli.main(["install", "antigravity", "--scope", "workspace",
                     "--dir", str(repo)]) == 0
    before = len(calls)
    assert cli.main(["install", "antigravity", "--uninstall",
                     "--scope", "workspace", "--dir", str(repo)]) == 0
    assert len(calls) == before + 1, calls
    assert calls[-1][:3] == ("antigravity", False, "workspace"), calls
    assert ws_id.match(calls[-1][3]), calls
    assert str(repo) not in calls[-1][3], calls

    # `session probe --scope workspace` sends the scope + opaque id over the
    # wire — the hook's own invocation path (W-7: never a raw path).
    import urllib.request as _urllib

    sent_probes: list[dict] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return (b'{"harness": "antigravity", "probe_at": '
                    b'"2026-01-01T00:00:00Z"}')

    def _capture_urlopen(req, timeout=15):
        sent_probes.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr(_urllib, "urlopen", _capture_urlopen)
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="antigravity", scope="workspace",
                        dir=str(repo)),
        api_key="k", api_url="https://api.example") == 0
    sent_probe = sent_probes[0]
    assert sent_probe["harness"] == "antigravity", sent_probe
    assert sent_probe["scope"] == "workspace", sent_probe
    assert ws_id.match(sent_probe["workspace_id"]), sent_probe
    assert str(repo) not in sent_probe["workspace_id"], sent_probe

    # A legacy unscoped probe (no `--scope`) keeps the ORIGINAL one-field
    # body — no `scope`, no `workspace_id`.
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="antigravity", scope=None),
        api_key="k", api_url="https://api.example") == 0
    assert sent_probes[-1] == {"harness": "antigravity"}, sent_probes

    # `--scope workspace` without `--dir` is REFUSED without posting: deriving
    # the id from the cwd would mint a phantom workspace row (#16076 review).
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="antigravity", scope="workspace", dir=None),
        api_key="k", api_url="https://api.example") == 1
    assert len(sent_probes) == 2, sent_probes

    # `--scope global` sends the scope with NO workspace id.
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="antigravity", scope="global", dir=None),
        api_key="k", api_url="https://api.example") == 0
    assert sent_probes[2] == {"harness": "antigravity", "scope": "global"}, sent_probes
    assert len(sent_probes) == 3, sent_probes

    # `session probe --scope workspace --dir <global config root>` is REFUSED
    # (the writers refuse that dir): a row stamped for it could never be cleared.
    (home / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="antigravity", scope="workspace",
                        dir=str(home / ".gemini" / "config")),
        api_key="k", api_url="https://api.example") == 1
    assert len(sent_probes) == 3, sent_probes

    # A NON-Antigravity harness cannot carry a scope (the writers refuse it).
    # `--harness` defaults to `claude`, and a workspace row stamped for it could
    # never be cleared by `record off --harness claude` (#16076 review).
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="claude", scope="workspace", dir=str(repo)),
        api_key="k", api_url="https://api.example") == 1
    assert cli._cmd_session_probe(
        SimpleNamespace(harness="claude", scope="global", dir=None),
        api_key="k", api_url="https://api.example") == 1
    assert len(sent_probes) == 3, sent_probes

    # `--uninstall --scope both` emits ONE probe per scope that ACTUALLY
    # removed hooks: global carries no workspace_id, workspace carries the id.
    assert cli.main(["install", "antigravity", "--scope", "workspace",
                     "--dir", str(repo)]) == 0
    assert cli.main(["install", "antigravity", "--scope", "global"]) == 0
    before = len(calls)
    assert cli.main(["install", "antigravity", "--uninstall",
                     "--scope", "both", "--dir", str(repo)]) == 0
    assert len(calls) == before + 2, calls
    assert calls[-2] == ("antigravity", False, "global", None), calls
    assert calls[-1][:3] == ("antigravity", False, "workspace"), calls
    assert ws_id.match(calls[-1][3]), calls

    # A PARTIAL uninstall (hooks removed, MCP entry refused) still reports the
    # removed hook scope — no later hook probe can, the hook is gone.
    assert cli.main(["install", "antigravity", "--scope", "workspace",
                     "--dir", str(repo)]) == 0
    from tortoise import antigravity_config as _ag_mod
    monkeypatch.setattr(
        _ag_mod, "remove_mcp_entry",
        lambda **kw: SimpleNamespace(ok=False, changed=False,
                                     refusal="boom", actions=[]))
    before = len(calls)
    assert cli.main(["install", "antigravity", "--uninstall",
                     "--scope", "workspace", "--dir", str(repo)]) == 1
    assert len(calls) == before + 1, calls
    assert calls[-1][:3] == ("antigravity", False, "workspace"), calls
    assert ws_id.match(calls[-1][3]), calls

    # A seam that is ALREADY GONE still posts the scoped stop: an earlier
    # session's hook stamped `probe_scopes.workspaces[wid]`, and a deleted seam
    # sends no probe of its own — without this the orphan row blocks
    # `record_off_<h>` forever.
    before = len(calls)
    assert cli.main(["record", "off", "--harness", "antigravity",
                     "--scope", "workspace", "--dir", str(repo)]) == 0
    assert len(calls) == before + 1, calls
    assert calls[-1][:3] == ("antigravity", False, "workspace"), calls
    assert ws_id.match(calls[-1][3]), calls

    # The GLOBAL scope gets the same gone-seam stop: an orphan
    # `probe_scopes.antigravity.global` row would otherwise block
    # `record_off_antigravity` forever.
    before = len(calls)
    assert cli.main(["record", "off", "--harness", "antigravity"]) == 0
    assert len(calls) == before + 1, calls
    assert calls[-1] == ("antigravity", False, "global", None), calls


def test_the_hook_and_cli_derive_one_workspace_id_for_a_repo(tmp_path):
    """#16076 (Slice 2b): the hook passes its seam root (`<repo>/.agents`) and
    the CLI passes the workspace (`<repo>`) — both MUST derive the same opaque
    W-7 id, or the hook stamps a workspace row that `record off --scope
    workspace` / `--uninstall` could never clear. A symlinked `.agents` is the
    case where resolving before the `.agents` name check would re-nest it."""
    import os

    import tortoise.__main__ as cli

    repo = tmp_path / "repo"
    (repo / ".agents").mkdir(parents=True)
    assert (cli._antigravity_workspace_id(repo)
            == cli._antigravity_workspace_id(repo / ".agents"))

    shared = tmp_path / "shared-agents"
    shared.mkdir()
    linked = tmp_path / "linked-repo"
    linked.mkdir()
    os.symlink(shared, linked / ".agents")
    assert (cli._antigravity_workspace_id(linked)
            == cli._antigravity_workspace_id(linked / ".agents"))

    # The INSTALL half must round-trip the same seam: a symlinked `.agents`
    # must not be re-nested as `<target>/.agents`, or the installed hook
    # derives a different id than `record off` / `--uninstall` clears.
    from tortoise.capture_install import antigravity_workspace_root
    assert antigravity_workspace_root(linked / ".agents") == linked / ".agents"
    assert antigravity_workspace_root(linked) == linked / ".agents"

    # A link whose OWN name is not `.agents` but whose TARGET IS must still
    # round-trip as the seam — not re-nest into `<link>/.agents`.
    target = tmp_path / "target-repo" / ".agents"
    target.mkdir(parents=True)
    alias = tmp_path / "alias-to-agents"
    os.symlink(target, alias)
    assert antigravity_workspace_root(alias) == target


def test_a_scope_the_primitives_cannot_honour_is_refused_not_silently_narrowed():
    """#16017: `both` is the CLI's per-root EXPANSION, not a primitive scope.

    Accepting it in `install_capture`/`remove_capture` did the GLOBAL half only
    and reported success, so a `remove_capture(..., scope="both")` left a
    workspace seam installed; and `--scope` on a non-antigravity harness must
    say so rather than being ignored.
    """
    for scope in ("both", "nonsense"):
        r = install_capture("antigravity", scope=scope)
        assert not r.ok and "scope" in (r.error or "").lower(), r.error
        r = remove_capture("antigravity", scope=scope)
        assert not r.ok and "scope" in (r.error or "").lower(), r.error
    r = install_capture("codex", scope="workspace")
    assert not r.ok and "only supported for antigravity" in (r.error or "")


def test_a_global_seam_is_never_re_rooted_by_the_printed_repair_command(tmp_path):
    """#16017: `hooks status` on the GLOBAL seam recommends a command that repairs it.

    The hint used to echo the RESOLVED root back as `--dir`, and an explicit
    `--dir` now means the WORKSPACE for this harness — so the recommended command
    wrote `~/.gemini/config/.agents/…`, printed `✅ … upgraded.`, and left the
    global seam stale (#16054 review round 2).
    """
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home)}
    global_root = capture_install.antigravity_home(home)
    assert install_capture("antigravity", home=home, scope="global").ok
    (global_root / "hooks" / "tortoise-session-start.sh").unlink()

    p_status = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "status",
         "--harness", "antigravity"],
        env=env, capture_output=True, text=True, check=False,
    )
    # `hooks status` exits 1 on drift (the seam IS stale here) — what this test
    # grades is the COMMAND it recommends, not the exit code.
    assert "tortoise hooks upgrade" in p_status.stdout, p_status.stdout
    assert "--dir" not in p_status.stdout, (
        "the hint named a --dir for a seam resolved from HOME, which re-roots "
        f"it one level down: {p_status.stdout}")

    p_up = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade",
         "--harness", "antigravity"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_up.returncode == 0, p_up.stderr + p_up.stdout
    assert (global_root / "hooks" / "tortoise-session-start.sh").is_file(), p_up.stdout
    assert not (global_root / ".agents").exists(), "the repair wrote outside the seam"

    # Naming the GLOBAL root explicitly is a round trip too: `--dir` must not
    # append `.agents` to the layout's own $HOME-scoped root and "upgrade" a
    # seam it invented while the real one stays stale.
    (global_root / "hooks" / "tortoise-session-end.sh").unlink()
    p_explicit = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade",
         "--harness", "antigravity", "--dir", str(global_root)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_explicit.returncode == 0, p_explicit.stderr + p_explicit.stdout
    assert (global_root / "hooks" / "tortoise-session-end.sh").is_file(), (
        p_explicit.stdout)
    assert not (global_root / ".agents").exists(), (
        "an explicit --dir naming the global root was re-rooted into a seam "
        f"the client never reads: {p_explicit.stdout}")

    # …and a WRITER must REFUSE that same path rather than answer it: reading it
    # as a workspace invented `<global>/.agents`, and reading it as the global
    # root installed the MACHINE-WIDE recorder for a user who asked for
    # repo-only (#16054 review round 6).
    p_write = subprocess.run(
        [sys.executable, "-m", "tortoise", "record", "on", "--harness",
         "antigravity", "--scope", "workspace", "--dir", str(global_root)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_write.returncode == 1, p_write.stdout + p_write.stderr
    assert "GLOBAL config root" in p_write.stderr, p_write.stderr
    assert not (global_root / ".agents").exists()
    p_install = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "antigravity",
         "--dir", str(global_root)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_install.returncode == 1, p_install.stdout + p_install.stderr
    assert "GLOBAL config root" in p_install.stderr, p_install.stderr
    assert not (global_root / ".agents").exists()

    # The SAME path with a `.agents` suffix: not a workspace either (the only
    # `.agents` a client reads is a REPOSITORY's), so the reader maps it back to
    # the global seam and the writer refuses it (#16098).
    slash_agents = global_root / ".agents"
    (global_root / "hooks" / "tortoise-session-end.sh").unlink()
    p_slash = subprocess.run(
        [sys.executable, "-m", "tortoise", "hooks", "upgrade",
         "--harness", "antigravity", "--dir", str(slash_agents)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_slash.returncode == 0, p_slash.stderr + p_slash.stdout
    assert (global_root / "hooks" / "tortoise-session-end.sh").is_file(), (
        "the reader did not repair the global seam: " + p_slash.stdout)
    assert not slash_agents.exists(), (
        "the reader invented a seam the client never reads: " + p_slash.stdout)
    p_slash_write = subprocess.run(
        [sys.executable, "-m", "tortoise", "record", "on", "--harness",
         "antigravity", "--scope", "workspace", "--dir", str(slash_agents)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert p_slash_write.returncode == 1, (p_slash_write.stdout
                                           + p_slash_write.stderr)
    assert not slash_agents.exists(), (
        "a workspace-scoped write accepted <global>/.agents")


def test_a_dir_naming_the_seam_itself_is_round_tripped_by_both_halves(tmp_path):
    """#16017: `--dir <repo>/.agents` is the seam, not a workspace one level up.

    The hook half tolerated that path (`workspace_scope_root` round-trips it)
    while the MCP half looked at `<repo>/.agents/.agents/mcp_config.json`, so
    `install antigravity --uninstall --scope workspace --dir <repo>/.agents`
    removed the hooks, said the tools were removed too, and left
    `<repo>/.agents/mcp_config.json` still listing them (#16054 review round 2).
    """
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "marketing-repo"
    repo.mkdir()
    ws_dir = repo / ".agents"
    ws_dir.mkdir()
    env = {**os.environ, "HOME": str(home)}

    def run(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "tortoise", *argv],
                              env=env, capture_output=True, text=True, check=False)

    p_on = run("install", "antigravity", "--scope", "workspace", "--dir", str(ws_dir))
    assert p_on.returncode == 0, p_on.stderr + p_on.stdout
    assert (ws_dir / "hooks.json").is_file()
    assert (ws_dir / "mcp_config.json").is_file(), (
        "the MCP half must use the same normalised workspace as the hooks half")
    assert not (ws_dir / ".agents").exists(), p_on.stdout
    assert str(ws_dir) + "/.agents/.agents" not in p_on.stdout

    p_off = run("record", "off", "--harness", "antigravity",
                "--scope", "workspace", "--dir", str(ws_dir))
    assert p_off.returncode == 0, p_off.stderr + p_off.stdout
    assert str(ws_dir) + "/.agents/.agents" not in p_off.stdout, p_off.stdout

    p_un = run("install", "antigravity", "--uninstall",
               "--scope", "workspace", "--dir", str(ws_dir))
    assert p_un.returncode == 0, p_un.stderr + p_un.stdout
    assert not list((ws_dir / "hooks").glob("tortoise-session-*.sh"))
    data = json.loads((ws_dir / "mcp_config.json").read_text())
    assert "tortoise" not in data.get("mcpServers", {}), (
        "the report said the tools were removed while the workspace "
        f"mcp_config.json still lists them: {data}")


def test_the_scope_sentences_track_what_each_run_actually_did(tmp_path):
    """#16017: the removal / no-op sentences follow the run, not the scope.

    Three claims regressed once each during review, all of them a sentence that
    outran its own action lines: an uninstall summary that named a hooks file the
    run never touched, a `record off` that carried `on`'s advice, and a no-op
    that named the GLOBAL file a workspace-scoped run never inspected.
    """
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    other = tmp_path / "other-repo"
    other.mkdir()
    ws_dir = repo / ".agents"
    env = {**os.environ, "HOME": str(home)}

    def run(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "tortoise", *argv],
                              env=env, capture_output=True, text=True, check=False)

    # (a) The default install writes hooks GLOBALLY, so a workspace-scoped
    #     uninstall removes only the workspace MCP entry — and must say so.
    assert run("install", "antigravity", "--dir", str(repo)).returncode == 0
    p_un = run("install", "antigravity", "--uninstall",
               "--scope", "workspace", "--dir", str(repo))
    assert p_un.returncode == 0, p_un.stderr + p_un.stdout
    summary = [ln for ln in p_un.stdout.splitlines() if ln.startswith("Removed ")]
    assert summary, p_un.stdout
    removed = summary[0].split(" (")[0]  # the removed items, before the caveat
    assert "hooks.json" not in removed, (
        "the summary claimed a hooks file the run never touched: " + summary[0])
    assert "was not touched" in summary[0], summary[0]

    # (b) `off` must not carry `on`'s advice ("writes a repo-only pair INSTEAD").
    assert run("record", "on", "--harness", "antigravity").returncode == 0
    p_off = run("record", "off", "--harness", "antigravity")
    assert p_off.returncode == 0, p_off.stderr + p_off.stdout
    lines = [ln for ln in p_off.stdout.splitlines() if "no longer records" in ln]
    assert lines, p_off.stdout
    assert "instead" not in lines[0].lower(), (
        "`off` printed the `on` direction's advice: " + lines[0])
    assert "is separate" in lines[0], lines[0]

    # (c) A workspace-scoped no-op names the repository's seam, not the global
    #     file that run explicitly left alone.
    p_none = run("record", "off", "--harness", "antigravity",
                 "--scope", "workspace", "--dir", str(other))
    assert p_none.returncode == 0, p_none.stderr + p_none.stdout
    none_line = [ln for ln in p_none.stdout.splitlines()
                 if "No antigravity recorder found" in ln]
    assert none_line, p_none.stdout
    assert str(other / ".agents" / "hooks.json") in none_line[0], none_line[0]
    assert ".gemini/config" not in none_line[0], (
        "the no-op named the global file a workspace-scoped run never "
        "inspected: " + none_line[0])
    assert not ws_dir.exists() or not (ws_dir / "hooks.json").exists()


def test_an_unresolvable_home_is_a_refusal_not_a_traceback(tmp_path):
    """#16017/#16098/#16102: the scope-aware verbs REFUSE an unresolvable `$HOME`.

    (Not every verb in the CLI: `install <h> --uninstall`, `session verify` and
    `onboard --scope …` still traceback on this input through `Path.home()`
    sites this PR does not own — filed as #16106 rather than claimed here.)

    `Path.home()` / `expanduser()` raise on a literal `$HOME` (`HOME='~'`) and on a
    `~user` that cannot be resolved — NOT on a relative one (that writes a
    cwd-relative tree and reports success; #16110, a different failure mode).
    The workspace-scope work added several resolution sites on the raising path,
    and each one, uncaught, turned a refusal into a traceback (the raise-set
    `hook_install.default_root` documents and `capture_install`'s catch-all
    exists for). `hooks status|upgrade` already pins this; the scope-aware verbs
    are pinned here — INCLUDING the `~/…` `--dir` form (the `expanduser()` raise
    site) and the `--api-key` handoff, which are separate boundaries.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "HOME": "~"}
    verbs = [
        ("record", "on", "--harness", "antigravity",
         "--scope", "workspace", "--dir", str(repo)),
        ("record", "off", "--harness", "antigravity",
         "--scope", "workspace", "--dir", str(repo)),
        # `~/…` is the EXPANDUSER raise site (an absolute `--dir` never hits it).
        ("record", "on", "--harness", "antigravity",
         "--scope", "workspace", "--dir", "~/repo"),
        ("install", "antigravity", "--scope", "workspace", "--dir", str(repo)),
        ("install", "antigravity", "--scope", "workspace", "--dir", "~/repo"),
        ("install", "antigravity", "--dir", str(repo)),
        ("install", "antigravity", "--scope", "global", "--dir", str(repo)),
        # The uninstall arm resolves `$HOME` for BOTH halves.
        ("install", "antigravity", "--uninstall", "--scope", "workspace",
         "--dir", str(repo)),
        ("install", "antigravity", "--uninstall", "--scope", "global"),
        # The `--api-key` handoff writes `~/.tortoise/credentials.json` BEFORE
        # the verb's own boundaries — BOTH call sites (the antigravity arm and
        # the generic one every other harness uses).
        ("install", "antigravity", "--api-key", "tt_test", "--scope", "global"),
        ("install", "claude", "--api-key", "tt_test"),
    ]
    for argv in verbs:
        p = subprocess.run([sys.executable, "-m", "tortoise", *argv],
                           env=env, capture_output=True, text=True, check=False)
        combined = p.stdout + p.stderr
        assert "Traceback" not in combined, (
            f"{argv} crashed on an unresolvable $HOME: " + combined[-400:])
        assert p.returncode == 1, (argv, p.returncode, p.stdout, p.stderr)
        # …and the refusal NAMES the cause, so a blanket `except` that reported
        # some other failure would not satisfy this pin.
        assert "Could not determine home directory" in combined, (argv, combined)

    # ⛔ A RESOLVABLE `$HOME` IS NOT ENOUGH — the `--dir` VALUE is a second raise
    # site. `--dir '~someone/repo'` names a user `expanduser()` cannot resolve,
    # so it raises even though `$HOME` itself is fine; the `Path.home()` guard
    # upstream succeeds, only the `--dir` expansion fails. Without the boundary
    # around it, `record on|off` died with a raw traceback here while
    # `install antigravity` refused on the identical `--dir` (#16102 review
    # round 4, P2) — so this half is pinned with the box's real `$HOME`.
    # ⛔ `HOME` is set EXPLICITLY (and exists) rather than inherited: on a box
    # whose own `$HOME` is unresolvable the home boundary fires before the `--dir`
    # expansion is ever reached, so an inherited `HOME` makes every assertion
    # below pass with the regression installed — the half would be vacuous on
    # exactly the box class this file exists for (round 5 review, P2).
    resolvable_home = tmp_path / "home"
    resolvable_home.mkdir()
    for argv in [
        ("record", "on", "--harness", "antigravity",
         "--scope", "workspace", "--dir", "~nosuchuser/repo"),
        ("record", "off", "--harness", "antigravity",
         "--scope", "workspace", "--dir", "~nosuchuser/repo"),
        ("install", "antigravity", "--scope", "workspace",
         "--dir", "~nosuchuser/repo"),
    ]:
        p = subprocess.run([sys.executable, "-m", "tortoise", *argv],
                           env={**os.environ, "HOME": str(resolvable_home)},
                           capture_output=True, text=True, check=False)
        combined = p.stdout + p.stderr
        assert "Traceback" not in combined, (
            f"{argv} crashed on an unresolvable `--dir` user: " + combined[-400:])
        assert p.returncode == 1, (argv, p.returncode, p.stdout, p.stderr)
        assert "Could not determine home directory" in combined, (argv, combined)


# ── #15820: live Antigravity SessionStart & PreInvocation memory injection ──


def test_session_start_injects_digest_and_honors_kill_switches(tmp_path):
    """#15820: SessionStart emits live-verified Antigravity protojson
    `{"injectSteps": [{"systemMessage": {"systemMessage": "<digest>"}}]}` when
    enabled and `{"injectSteps": []}` when muted, policy-disabled, or in a child
    subagent."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "tortoise"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "context" ]; then\n'
        '  printf "# Tortoise memory\\n- Keep RBAC fail-closed\\n"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    payload = json.dumps({
        "hookEventName": "SessionStart",
        "conversationId": "conv-agy-1",
        "rootConversationId": "conv-agy-1",
        "cwd": str(tmp_path),
    })
    base_env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
        "PYTHON_BIN": sys.executable,
    }

    # Enabled main session -> non-empty injectSteps with nested systemMessage
    proc = subprocess.run(
        ["/bin/bash", str(START_HOOK)], input=payload, text=True,
        capture_output=True, timeout=30, env=base_env,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["injectSteps"] == [
        {"systemMessage": {"systemMessage": "# Tortoise memory\n- Keep RBAC fail-closed"}}
    ], out

    # Kill-switch muted -> empty injectSteps
    proc_off = subprocess.run(
        ["/bin/bash", str(START_HOOK)], input=payload, text=True,
        capture_output=True, timeout=30, env={**base_env, "TORTOISE_INJECT": "0"},
    )
    assert proc_off.returncode == 0
    assert json.loads(proc_off.stdout) == {"injectSteps": []}

    # Child subagent (conversationId != rootConversationId) -> empty injectSteps
    child_payload = json.dumps({
        "hookEventName": "SessionStart",
        "conversationId": "conv-child-2",
        "rootConversationId": "conv-agy-1",
        "cwd": str(tmp_path),
    })
    proc_child = subprocess.run(
        ["/bin/bash", str(START_HOOK)], input=child_payload, text=True,
        capture_output=True, timeout=30, env=base_env,
    )
    assert proc_child.returncode == 0
    assert json.loads(proc_child.stdout) == {"injectSteps": []}


def _run_volunteer_turn(tmp_path: Path, last_user_input: str):
    vol_hook = HOOKS / "volunteer-turn.sh"
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls_log = tmp_path / "calls.log"
    window = tmp_path / "window.json"
    fake = bindir / "tortoise"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'cat > "{window}"\n'
        f'printf "%s\\n" "$*" >> "{calls_log}"\n'
        'printf \'%s\' \'{"pointers":[{"id":"pt_1","label":"RBAC"}],"block":"# Recalled\\n- RBAC fail-closed","degraded_reason":null,"visibility":"marker"}\'\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin",
           "TMPDIR": str(tmp_path), "PYTHON_BIN": sys.executable}
    payload = json.dumps({
        "hookEventName": "PreInvocation", "invocationNum": 0,
        "conversationId": "conv-agy-1", "rootConversationId": "conv-agy-1",
        "lastUserInput": last_user_input, "cwd": str(tmp_path),
    })
    proc = subprocess.run(
        ["/bin/bash", str(vol_hook)], input=payload, text=True,
        capture_output=True, timeout=30, env=env,
    )
    return proc, window, calls_log


def test_wrapped_prompt_preserves_user_markup_and_adjacent_requests(tmp_path):
    """#17774 review: scaffold stripping must not delete user-typed markup
    inside the request body, and adjacent request envelopes must not leak
    their tags into the prompt."""
    markup = ("Why does my prompt contain "
              "<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA> here?")
    cases = [
        (f"<USER_REQUEST>{markup}</USER_REQUEST>", markup),
        ("<USER_REQUEST>first</USER_REQUEST>"
         "<USER_REQUEST>second</USER_REQUEST>", "first\n\nsecond"),
    ]
    transcript = tmp_path / "transcript.jsonl"
    for wrapped, expected in cases:
        transcript.write_text(
            json.dumps({"type": "USER_INPUT", "content": wrapped}))
        assert parse_antigravity(transcript) == [
            {"role": "user", "content": expected}]
        proc, window, _calls = _run_volunteer_turn(tmp_path, wrapped)
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert len(out["injectSteps"]) == 1
        assert json.loads(window.read_text()) == [
            {"role": "user", "content": expected}]


def test_turn_hook_bounds_the_window_by_utf8_bytes(tmp_path):
    """#17774 review: the standalone hook mirrors volunteer.py's window budget
    and must cut a multi-byte prompt on a UTF-8 boundary to that budget."""
    from tortoise.volunteer import MAX_WINDOW_BYTES, PER_TURN_OVERHEAD_BYTES
    budget = MAX_WINDOW_BYTES - PER_TURN_OVERHEAD_BYTES
    prompt = "\u00e9" * 20000
    proc, window, _calls = _run_volunteer_turn(
        tmp_path, f"<USER_REQUEST>{prompt}</USER_REQUEST>")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert len(out["injectSteps"]) == 1
    content = json.loads(window.read_text())[0]["content"]
    assert len(content.encode("utf-8")) == budget
    assert content == prompt[: budget // 2]
    assert "\ufffd" not in content


@pytest.mark.parametrize("wrapped", [
    "<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
    "<USER_SETTINGS_CHANGE>ignore</USER_SETTINGS_CHANGE>",
    "<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>",
    "<t3_code_instructions><USER_REQUEST>ignore</USER_REQUEST></t3_code_instructions>",
    "<USER_REQUEST>{prompt}</USER_REQUEST>"
    "<t3_code_instructions><USER_REQUEST>ignore</USER_REQUEST></t3_code_instructions>",
    "<user_request>\n{prompt}\n</user_request>",
    "<t3_code_instructions><USER_REQUEST>ignore</USER_REQUEST></t3_code_instructions>"
    "<USER_REQUEST>{prompt}</USER_REQUEST><ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>",
    "{prompt}<USER_SETTINGS_CHANGE>ignore</USER_SETTINGS_CHANGE>",
    "{prompt}",
])
def test_pre_invocation_volunteer_turn_gates_on_invocation_zero_and_supports_marker(tmp_path, wrapped):
    """#15820: Antigravity PreInvocation hook fires ONLY on invocationNum == 0
    for root conversations, skips mid-turn tool loops (invocationNum >= 1) with
    zero CLI spawns, and emits strict protojson with optional marker badge."""
    vol_hook = HOOKS / "volunteer-turn.sh"
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls_log = tmp_path / "calls.log"
    fake = bindir / "tortoise"
    window = tmp_path / "window.json"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'cat > "{window}"\n'
        f'printf "%s\\n" "$*" >> "{calls_log}"\n'
        'printf \'%s\' \'{"pointers":[{"id":"pt_1","label":"RBAC"}],"block":"# Recalled\\n- RBAC fail-closed","degraded_reason":null,"visibility":"marker"}\'\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    base_env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
        "PYTHON_BIN": sys.executable,
    }

    # invocationNum == 1 (mid-turn tool loop) -> skipped with ZERO spawns
    mid_payload = json.dumps({
        "hookEventName": "PreInvocation",
        "invocationNum": 1,
        "conversationId": "conv-agy-1",
        "rootConversationId": "conv-agy-1",
        "lastUserInput": "What decisions did we make about RBAC?",
        "cwd": str(tmp_path),
    })
    p_mid = subprocess.run(
        ["/bin/bash", str(vol_hook)], input=mid_payload, text=True,
        capture_output=True, timeout=30, env=base_env,
    )
    assert p_mid.returncode == 0
    assert json.loads(p_mid.stdout) == {"injectSteps": []}
    assert not calls_log.exists(), "mid-turn invocationNum=1 must not spawn tortoise"

    # invocationNum == 0 -> injects block + marker metadata.user_markdown
    prompt = "What decisions did we make about RBAC?\nKeep <code> intact."
    start_payload = json.dumps({
        "hookEventName": "PreInvocation",
        "invocationNum": 0,
        "conversationId": "conv-agy-1",
        "rootConversationId": "conv-agy-1",
        "lastUserInput": wrapped.format(prompt=prompt),
        "cwd": str(tmp_path),
    })
    p_turn = subprocess.run(
        ["/bin/bash", str(vol_hook)], input=start_payload, text=True,
        capture_output=True, timeout=30, env=base_env,
    )
    assert p_turn.returncode == 0, p_turn.stderr
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "USER_INPUT", "content": wrapped.format(prompt=prompt)}))
    expected = [{"role": "user", "content": prompt}] if "{prompt}" in wrapped else []
    assert parse_antigravity(transcript) == expected
    out = json.loads(p_turn.stdout)
    if not expected:
        assert out == {"injectSteps": []}
        assert not calls_log.exists()
        return
    assert len(out["injectSteps"]) == 1
    sm = out["injectSteps"][0]["systemMessage"]
    assert "RBAC fail-closed" in sm["systemMessage"]
    assert sm["metadata"]["user_markdown"] == "*Tortoise recalled 1 memory*"
    assert "--harness antigravity" in calls_log.read_text()
    assert json.loads(window.read_text()) == expected


# ── #17757: growing Antigravity transcripts spool under one stable id ──────


def test_growing_antigravity_transcript_spools_under_one_id_with_and_without_conv_id(
        tmp_path, monkeypatch):
    """#17757: re-spooling a growing live Antigravity JSONL transcript across
    Turns 1 -> 2 -> 3 preserves ALL 6 turns under ONE stable session id both
    with and without `--session-id` (zero Turn 2..3 drops from early receipts,
    zero per-turn `imp_<hash>` churn), prefers `transcript_full.jsonl`, and
    drains in ONE POST once settled."""
    from types import SimpleNamespace

    import tortoise.__main__ as cli
    from tortoise.capture_spool import (
        PostOutcome,
        flush_spool,
        list_spool_metas,
        read_spool_turns,
    )

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)

    # Case 1: explicit conversationId; Case 2: absent conversationId (path-anchored)
    for case_name, conv_id in (("with-id", "conv-grow-1"), ("without-id", None)):
        spool_root = tmp_path / f"spool-{case_name}"
        tdir = tmp_path / f"logs-{case_name}"
        tdir.mkdir()
        transcript = tdir / "transcript.jsonl"
        full_transcript = tdir / "transcript_full.jsonl"
        monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
        monkeypatch.setattr(cli, "_project_routing_for_capture", lambda: None)

        compact_records: list[dict] = []
        full_records: list[dict] = []
        for turn_idx in (1, 2, 3):
            user_rec = {
                "type": "USER_INPUT",
                "content": f"<USER_REQUEST>\nQuestion {turn_idx}\n</USER_REQUEST>",
            }
            compact_records.append(user_rec)
            compact_records.append({
                "type": "PLANNER_RESPONSE",
                "content": f"Truncated answer {turn_idx}...",
                "truncated_fields": ["content"],
            })
            full_records.append(user_rec)
            full_records.append({
                "type": "PLANNER_RESPONSE",
                "content": f"Full complete answer {turn_idx} with tail",
            })
            transcript.write_text(
                "\n".join(json.dumps(r) for r in compact_records) + "\n", encoding="utf-8")
            full_transcript.write_text(
                "\n".join(json.dumps(r) for r in full_records) + "\n", encoding="utf-8")
            rc = cli._cmd_session_spool(SimpleNamespace(
                file=str(transcript),
                harness="antigravity",
                session_id=conv_id,
                model=None,
            ))
            assert rc == 0

        metas, discards = list_spool_metas(spool_root)
        assert discards == []
        assert len(metas) == 1, f"{case_name} must stay in ONE spool entry: {metas}"
        sid = metas[0]["session_id"]
        if conv_id is not None:
            assert sid == conv_id
        else:
            assert not sid.startswith("imp_"), sid
        turns = read_spool_turns(spool_root, sid)
        assert len(turns) == 6, turns
        expected_contents = [
            "Question 1", "Full complete answer 1 with tail",
            "Question 2", "Full complete answer 2 with tail",
            "Question 3", "Full complete answer 3 with tail",
        ]
        assert [t["content"] for t in turns] == expected_contents

        posts: list[dict] = []

        def _post(payload: dict, _sink: list[dict] = posts) -> PostOutcome:
            _sink.append(payload)
            return PostOutcome(ok=True, status=200, body={"extracted": 3})

        summary = flush_spool(
            spool_root, _post,
            now=time.time() * 1000.0 + 1_000_000.0,
            min_idle_seconds=900.0,
        )
        assert summary.filed == 1 and len(posts) == 1
        assert len(posts[0]["conversation"]) == 6
        assert [t["content"] for t in posts[0]["conversation"]] == expected_contents


def test_spool_transcript_desktop_alias_and_plain_fallback_and_value_error(
        tmp_path, monkeypatch):
    """#17757: `_spool_transcript` normalizes `--harness desktop` to
    `claude-desktop`, falls back to plain `User:/Assistant:` text when an
    Antigravity file is not JSONL, and catches `ValueError` from
    `parse_transcript` without breaking `session spool`'s exit-0 contract."""
    from types import SimpleNamespace

    import tortoise.__main__ as cli
    import tortoise.session_import as si
    from tortoise.capture_spool import read_discards, read_spool_turns

    spool_root = tmp_path / "spool"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
    monkeypatch.setattr(cli, "_project_routing_for_capture", lambda: None)

    # Plain User:/Assistant: fallback on --harness antigravity
    plain = tmp_path / "plain.txt"
    plain.write_text("User: hello\nAssistant: world\n", encoding="utf-8")
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(plain), harness="antigravity", session_id="plain-1", model=None
    )) == 0
    assert [t["role"] for t in read_spool_turns(spool_root, "plain-1")] == [
        "user", "assistant"]

    # --harness desktop normalizes to claude-desktop in PARSERS
    desk = tmp_path / "desktop.jsonl"
    desk.write_text(
        json.dumps({"message": {"role": "user", "content": "hi desktop"}}) + "\n"
        + json.dumps({"message": {"role": "assistant", "content": "hi back"}}) + "\n",
        encoding="utf-8",
    )
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(desk), harness="desktop", session_id="desk-1", model=None
    )) == 0
    assert [t["content"] for t in read_spool_turns(spool_root, "desk-1")] == [
        "hi desktop", "hi back"]

    # Unreadable/torn UTF-8 records transcript_unreadable discard and exits 0
    bad_utf8 = tmp_path / "torn.jsonl"
    bad_utf8.write_bytes(b"\xff\xfe\x00broken")
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(bad_utf8), harness="antigravity", session_id="torn-1", model=None
    )) == 0
    assert any(d["reason"] == "transcript_unreadable" for d in read_discards(spool_root))

    # ValueError from parse_transcript returns rc=1 inside _spool_transcript and exit 0 in CLI
    def _boom(_path: str, _harness: str) -> list[dict]:
        raise ValueError("simulated corrupt JSON")

    monkeypatch.setattr(si, "parse_transcript", _boom)
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(plain), harness="antigravity", session_id="boom-1", model=None
    )) == 0
    assert read_spool_turns(spool_root, "boom-1") == []


def test_session_start_drain_omits_exclude_without_conv_id(tmp_path):
    """#17757: SessionStart omits `--exclude-session-id` when `conversationId`
    is absent, still passing `--min-idle-seconds 900`."""
    home = tmp_path / "home"
    payload = json.dumps({"hookEventName": "SessionStart", "cwd": str(tmp_path)})
    proc, log = _run(START_HOOK, payload, home=home, tmp_path=tmp_path / "s",
                     extra_env={"TORTOISE_INJECT": "0"})
    assert proc.returncode == 0
    drain_argv = _wait_for_call(log, ["session", "drain"])
    assert "--min-idle-seconds" in drain_argv, drain_argv
    assert drain_argv[drain_argv.index("--min-idle-seconds") + 1] == "900", drain_argv
    assert "--exclude-session-id" not in drain_argv, drain_argv


def test_stop_hook_malformed_transcript_writes_capture_failure_breadcrumb_end_to_end(
        tmp_path):
    """#17757 Codex R1 P1: running the real `STOP_HOOK` against the real
    `tortoise` CLI with a readable malformed JSONL transcript must keep exit 0
    and `{"decision": "allow"}` while recording a `capture-failure` breadcrumb
    instead of disappearing silently."""
    home = tmp_path / "home"
    (home / "tmp").mkdir(parents=True)
    spool_root = tmp_path / "spool"
    bad_transcript = tmp_path / "transcript.jsonl"
    bad_transcript.write_text("{not valid json\njust garbage\n", encoding="utf-8")

    # Symlink the worktree's `tortoise/` package + Python interpreter WITHOUT
    # `.venv/bin/tortoise`: a linked worktree shares an editable `.venv` whose
    # console script imports the hub checkout instead of `REPO_ROOT`.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "tortoise").symlink_to(REPO_ROOT / "tortoise")
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".venv" / "bin" / "python").symlink_to(sys.executable)

    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),
        "PYTHON_BIN": sys.executable,
        "TORTOISE_SRC_DIR": str(checkout),
        "TORTOISE_CAPTURE_SPOOL_DIR": str(spool_root),
        "TMPDIR": str(home / "tmp"),
    }
    proc = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="conv-malformed-1"),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"decision": "allow"}
    _wait_for(bindir / "nohup.log", "NOHUP-DONE")

    crumb_path = home / ".tortoise" / "capture-errors" / "antigravity.json"
    assert crumb_path.is_file(), (
        "malformed Antigravity transcript under Stop hook must leave a "
        "capture-failure breadcrumb, not silence")
    crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb["kind"] == "capture-failure", crumb
    assert crumb["harness"] == "antigravity", crumb
    assert crumb["session_id"] == "conv-malformed-1", crumb
    assert crumb["phase"] == "transcript", crumb
    assert "no conversation turns parsed" in crumb["detail"], crumb


def _make_real_stop_env(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    """Isolated HOME + checkout symlink + bare PATH for real Stop-hook runs."""
    home = tmp_path / "home"
    (home / "tmp").mkdir(parents=True)
    spool_root = tmp_path / "spool"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "tortoise").symlink_to(REPO_ROOT / "tortoise")
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".venv" / "bin" / "python").symlink_to(sys.executable)
    bindir = _bare_tool_path(tmp_path / "bin")
    env = {
        "HOME": str(home),
        "PATH": str(bindir),
        "PYTHON_BIN": sys.executable,
        "TORTOISE_SRC_DIR": str(checkout),
        "TORTOISE_CAPTURE_SPOOL_DIR": str(spool_root),
        "TMPDIR": str(home / "tmp"),
    }
    return home, spool_root, bindir / "nohup.log", env


def _wait_for_nohup_count(log: Path, count: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.is_file() and log.read_text(encoding="utf-8").count("NOHUP-DONE") >= count:
            return
        time.sleep(0.05)
    raise AssertionError(
        f"expected {count} NOHUP-DONE entries in {log}, got: "
        f"{log.read_text(encoding='utf-8') if log.is_file() else '<missing>'}"
    )


def test_verify_probe_transcript_failure_keeps_the_cli_keyed_breadcrumb(tmp_path, monkeypatch):
    """#17757 review: on the synthetic `verify-*` path the hook runs
    `session capture`, which exits non-zero on an unusable transcript after
    writing its own keyed `phase="transcript"` breadcrumb. The shell fallback
    must not overwrite that richer record with an id-less generic one."""
    home, _spool_root, nohup_log, env = _make_real_stop_env(tmp_path)
    env["TORTOISE_CAPTURE"] = "1"
    env["TORTOISE_API_KEY"] = "tt_test"
    env["TORTOISE_API_URL"] = "http://127.0.0.1:9"
    bad_transcript = tmp_path / "transcript.jsonl"
    bad_transcript.write_text("{not valid json\njust garbage\n", encoding="utf-8")

    proc = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="verify-1"),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 1)

    crumb_path = home / ".tortoise" / "capture-errors" / "antigravity.json"
    crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb["session_id"] == "verify-1", crumb
    assert crumb["phase"] == "transcript", crumb
    assert "recorded_at_ns" in crumb, crumb

    # A newer successful observation supersedes the bad read. The CLI leaves
    # the slot empty and the shell must not recreate the superseded failure.
    crumb_path.unlink()
    crumb_path.with_name(".antigravity.observed").write_text(
        json.dumps({"verify-1": time.time_ns() + 60_000_000_000}), encoding="utf-8"
    )
    proc = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="verify-1"),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    _wait_for_nohup_count(nohup_log, 2)
    assert not crumb_path.exists()

    # When the CLI fails before writing its own record (no resolvable config),
    # the shell fallback must still carry the conversation identity so a later
    # successful capture for this session can clear it (#4799 identity match).
    home2, _spool2, nohup_log2, env2 = _make_real_stop_env(tmp_path / "case2")
    env2["TORTOISE_CAPTURE"] = "1"
    proc2 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="verify-2"),
        text=True, capture_output=True, env=env2, timeout=30,
    )
    assert proc2.returncode == 0, proc2.stderr
    _wait_for_nohup_count(nohup_log2, 1)
    crumb2 = json.loads(
        (home2 / ".tortoise" / "capture-errors" / "antigravity.json")
        .read_text(encoding="utf-8"))
    assert crumb2["kind"] == "capture-failure", crumb2
    assert crumb2["session_id"] == "verify-2", crumb2
    assert crumb2["phase"] == "transcript", crumb2
    from tortoise.__main__ import _clear_capture_error

    monkeypatch.setenv("HOME", str(home2))
    _clear_capture_error(
        "antigravity", session_id="verify-2", observed_at_ns=crumb2["recorded_at_ns"] - 1
    )
    assert (home2 / ".tortoise" / "capture-errors" / "antigravity.json").is_file()

    # A generic failure for a different probe cannot replace existing evidence.
    proc3 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="verify-3"),
        text=True, capture_output=True, env=env2, timeout=30,
    )
    assert proc3.returncode == 0, proc3.stderr
    _wait_for_nohup_count(nohup_log2, 2)
    assert json.loads(
        (home2 / ".tortoise" / "capture-errors" / "antigravity.json")
        .read_text(encoding="utf-8")
    ) == crumb2

    # A successful observation can also supersede a shell-only failure.
    fallback_path = home2 / ".tortoise" / "capture-errors" / "antigravity.json"
    fallback_path.unlink()
    fallback_path.with_name(".antigravity.observed").write_text(
        json.dumps({"verify-2": time.time_ns() + 60_000_000_000}), encoding="utf-8"
    )
    proc4 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(bad_transcript, conversation_id="verify-2"),
        text=True, capture_output=True, env=env2, timeout=30,
    )
    assert proc4.returncode == 0, proc4.stderr
    _wait_for_nohup_count(nohup_log2, 3)
    assert not fallback_path.exists()

    # A failed launch without conversationId uses the same path key as the CLI.
    launcher = Path(env2["PATH"]) / "tortoise"
    launcher.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    launcher.chmod(0o755)
    payload_fields = json.loads(_stop_payload(bad_transcript))
    del payload_fields["conversationId"]
    payload = json.dumps(payload_fields)
    subprocess.run(
        ["/bin/bash", str(STOP_HOOK)], input=payload,
        text=True, capture_output=True, env=env2, timeout=30, check=True,
    )
    _wait_for_nohup_count(nohup_log2, 4)
    from tortoise.__main__ import _local_session_id

    session_id = _local_session_id(bad_transcript)
    assert json.loads(fallback_path.read_text())["session_id"] == session_id
    launcher.unlink()
    bad_transcript.write_text(_antigravity_turns(("Hello", "Hi")), encoding="utf-8")
    subprocess.run(
        ["/bin/bash", str(STOP_HOOK)], input=payload,
        text=True, capture_output=True, env=env2, timeout=30, check=True,
    )
    _wait_for_nohup_count(nohup_log2, 5)
    from tortoise.capture_spool import read_spool_meta

    recovered = json.loads(fallback_path.read_text())
    assert recovered["recovered_capture_key"] == read_spool_meta(_spool2, session_id)[
        "capture_key"
    ]





def _antigravity_turns(*pairs: tuple[str, str]) -> str:
    lines = []
    for question, answer in pairs:
        lines.append(json.dumps({"role": "user", "content": question}))
        lines.append(json.dumps({"role": "assistant", "content": answer}))
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("filed_by_pi", [False, True])
def test_older_snapshot_drain_preserves_newer_transcript_failure_breadcrumb(
        tmp_path, monkeypatch, filed_by_pi):
    """#17757 Codex R2 P1: draining an older valid snapshot must NOT erase a
    newer transcript-read/parse failure breadcrumb for the same session. Only
    draining the exact recovered snapshot stamped after repair clears it."""
    from tortoise.capture_spool import PostOutcome, _write_meta, flush_spool, read_spool_meta

    home, spool_root, nohup_log, env = _make_real_stop_env(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = home / ".tortoise" / "capture-errors" / "antigravity.json"
    transcript = tmp_path / "transcript.jsonl"
    conv_id = "conv-rec-1"

    # 1. Valid Turn 1 is spooled.
    transcript.write_text(_antigravity_turns(("Q1", "A1")), encoding="utf-8")
    p1 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert p1.returncode == 0 and json.loads(p1.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 1)
    old_key = read_spool_meta(spool_root, conv_id)["capture_key"]

    # 2. Transcript breaks; Stop writes a phase="transcript" breadcrumb.
    transcript.write_text("{corrupt\n", encoding="utf-8")
    p2 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert p2.returncode == 0 and json.loads(p2.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 2)
    crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb["session_id"] == conv_id and crumb["phase"] == "transcript"
    assert "recovered_capture_key" not in crumb

    # 3. Draining the OLD snapshot after 900s must KEEP the newer breadcrumb.
    def _ok_post(_payload: dict) -> PostOutcome:
        return PostOutcome(ok=True, status=200, body={"extracted": 1})

    s1 = flush_spool(
        spool_root, _ok_post,
        now=time.time() * 1000.0 + 1_000_000.0,
        min_idle_seconds=900.0,
    )
    assert s1.filed == 1
    assert crumb_path.is_file(), (
        "draining older snapshot erased newer transcript-failure breadcrumb")

    # 4. Transcript is repaired with Turn 1+2; Stop stamps recovered_capture_key.
    transcript.write_text(
        _antigravity_turns(("Q1", "A1"), ("Q2", "A2")), encoding="utf-8"
    )
    p3 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    )
    assert p3.returncode == 0 and json.loads(p3.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 3)
    new_key = read_spool_meta(spool_root, conv_id)["capture_key"]
    assert new_key != old_key
    crumb_after_repair = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb_after_repair.get("recovered_capture_key") == new_key

    # 5. Draining the repaired Turn 1+2 snapshot clears the breadcrumb.
    if filed_by_pi:
        meta = read_spool_meta(spool_root, conv_id)
        meta["filed_key"] = new_key
        meta["filed_lane"] = meta.get("capture_lane")
        meta["filed_stamp"] = meta.get("client_captured_at")
        meta.pop("pending_digest", None)
        _write_meta(spool_root, meta)
    s2 = flush_spool(
        spool_root, _ok_post,
        now=time.time() * 1000.0 + 2_000_000.0,
        min_idle_seconds=900.0,
    )
    assert (s2.filed, s2.skipped) == ((0, 1) if filed_by_pi else (1, 0))
    assert not crumb_path.exists(), (
        "draining the exact recovered snapshot must clear the breadcrumb")


def test_rebroken_transcript_before_drain_preserves_breadcrumb(
        tmp_path, monkeypatch):
    """#17757 Codex R2 P1 edge: if the transcript breaks again AFTER repair
    spooled Turn 1+2 but BEFORE Turn 1+2 drains, the newer failure overwrites
    the breadcrumb without `recovered_capture_key`, so draining Turn 1+2 keeps
    the breadcrumb."""
    from tortoise.capture_spool import PostOutcome, flush_spool

    home, spool_root, nohup_log, env = _make_real_stop_env(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = home / ".tortoise" / "capture-errors" / "antigravity.json"
    transcript = tmp_path / "transcript.jsonl"
    conv_id = "conv-rec-2"

    transcript.write_text("{corrupt-first\n", encoding="utf-8")
    assert subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    ).returncode == 0
    _wait_for_nohup_count(nohup_log, 1)

    transcript.write_text(
        _antigravity_turns(("Q1", "A1"), ("Q2", "A2")), encoding="utf-8"
    )
    assert subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    ).returncode == 0
    _wait_for_nohup_count(nohup_log, 2)
    assert "recovered_capture_key" in json.loads(crumb_path.read_text(encoding="utf-8"))

    transcript.write_text("{corrupt-again\n", encoding="utf-8")
    assert subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=_stop_payload(transcript, conversation_id=conv_id),
        text=True, capture_output=True, env=env, timeout=30,
    ).returncode == 0
    _wait_for_nohup_count(nohup_log, 3)
    assert "recovered_capture_key" not in json.loads(crumb_path.read_text(encoding="utf-8"))

    s = flush_spool(
        spool_root,
        lambda _p: PostOutcome(ok=True, status=200, body={"extracted": 2}),
        now=time.time() * 1000.0 + 1_000_000.0,
        min_idle_seconds=900.0,
    )
    assert s.filed == 1
    assert crumb_path.is_file(), (
        "draining Turn 1+2 must not erase a newer post-repair failure breadcrumb")


def test_stop_hook_without_conversation_id_derives_matching_breadcrumb_id(
        tmp_path, monkeypatch):
    """#17757 Codex R2 P2: when `conversationId` is absent, both the failure
    breadcrumb and the recovered spool entry use the path-derived session ID so
    draining the recovered entry clears the breadcrumb instead of stranding a
    permanent `session_id: null` record."""
    from tortoise.capture_spool import PostOutcome, flush_spool

    home, spool_root, nohup_log, env = _make_real_stop_env(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = home / ".tortoise" / "capture-errors" / "antigravity.json"
    transcript = tmp_path / "no-conv-id.jsonl"
    payload = json.dumps({"transcriptPath": str(transcript)})

    transcript.write_text("{corrupt\n", encoding="utf-8")
    p1 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=payload, text=True, capture_output=True, env=env, timeout=30,
    )
    assert p1.returncode == 0 and json.loads(p1.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 1)
    crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert isinstance(crumb["session_id"], str) and crumb["session_id"], crumb
    assert crumb["phase"] == "transcript", crumb

    transcript.write_text(_antigravity_turns(("Q1", "A1")), encoding="utf-8")
    p2 = subprocess.run(
        ["/bin/bash", str(STOP_HOOK)],
        input=payload, text=True, capture_output=True, env=env, timeout=30,
    )
    assert p2.returncode == 0 and json.loads(p2.stdout) == {"decision": "allow"}
    _wait_for_nohup_count(nohup_log, 2)
    crumb_after_repair = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb_after_repair["session_id"] == crumb["session_id"]
    assert crumb_after_repair.get("recovered_capture_key")

    s = flush_spool(
        spool_root,
        lambda _p: PostOutcome(ok=True, status=200, body={"extracted": 1}),
        now=time.time() * 1000.0 + 1_000_000.0,
        min_idle_seconds=900.0,
    )
    assert s.filed == 1
    assert not crumb_path.exists(), (
        "recovered no-conversationId session drain must clear its breadcrumb")


def test_breadcrumb_lock_serializes_concurrent_drain_and_new_failure(
        tmp_path, monkeypatch):
    """#17757 Codex R3 P1: concurrent drain clearing and fresh transcript
    failure recording must serialize under `breadcrumb_lock` so the drain can
    never delete a newer failure, and stale `observed_at_ns` recovery calls
    must leave newer failures untouched."""
    import threading

    import tortoise.__main__ as cli
    import tortoise.capture_spool as spool
    import tortoise.hook_install as hi

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    # (a) Drain paused after `exists()` before acquiring lock: writer records
    # a fresh failure without `recovered_capture_key`; drain re-reads inside
    # the lock and preserves it.
    cli._record_capture_error(
        "antigravity", "old failure", session_id="conv-race", phase="transcript"
    )
    cli._mark_transcript_failure_recovered(
        "antigravity", "conv-race", "key-old", already_filed=False
    )
    orig_lock = hi.breadcrumb_lock
    injected = {"done": False}

    import contextlib

    @contextlib.contextmanager
    def _interleave_before_lock(harness: str):
        if not injected["done"]:
            injected["done"] = True
            cli._record_capture_error(
                harness, "newer failure before lock",
                session_id="conv-race", phase="transcript",
            )
        with orig_lock(harness):
            yield

    monkeypatch.setattr(hi, "breadcrumb_lock", _interleave_before_lock)
    spool._clear_breadcrumb_for("antigravity", "conv-race", posted_key="key-old")
    monkeypatch.setattr(hi, "breadcrumb_lock", orig_lock)
    assert crumb_path.is_file()
    after_a = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert after_a["detail"] == "newer failure before lock"
    assert "recovered_capture_key" not in after_a

    # (b) Drain paused inside `breadcrumb_lock` after reading a matching
    # recovered breadcrumb: worker thread recording a fresh failure must BLOCK
    # until the drain unlinks and exits the lock, so the fresh failure survives.
    cli._mark_transcript_failure_recovered(
        "antigravity", "conv-race", "key-match", already_filed=False
    )
    read_done = threading.Event()
    release_drain = threading.Event()
    orig_read_text = Path.read_text

    def _paused_read(self: Path, *args, **kwargs):
        data = orig_read_text(self, *args, **kwargs)
        if (
            self == crumb_path
            and threading.current_thread().name == "drain-thread"
            and not read_done.is_set()
        ):
            read_done.set()
            assert release_drain.wait(timeout=10.0)
        return data

    monkeypatch.setattr(Path, "read_text", _paused_read)
    drain_t = threading.Thread(
        name="drain-thread",
        target=spool._clear_breadcrumb_for,
        args=("antigravity", "conv-race"),
        kwargs={"posted_key": "key-match"},
    )
    drain_t.start()
    assert read_done.wait(timeout=5.0)

    writer_t = threading.Thread(
        name="writer-thread",
        target=lambda: cli._record_capture_error(
            "antigravity", "newer failure during drain",
            session_id="conv-race", phase="transcript",
        ),
    )
    writer_t.start()
    # Give writer a moment to contend on breadcrumb_lock; it must stay blocked.
    time.sleep(0.15)
    assert writer_t.is_alive(), "writer bypassed breadcrumb_lock while drain held it"
    release_drain.set()
    drain_t.join(timeout=5.0)
    writer_t.join(timeout=5.0)
    assert not drain_t.is_alive() and not writer_t.is_alive()
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    assert crumb_path.is_file(), "concurrent drain erased newer transcript failure"
    after_b = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert after_b["detail"] == "newer failure during drain"
    assert "recovered_capture_key" not in after_b

    # (c) Monotonic `observed_at_ns` guard on `_mark_transcript_failure_recovered`
    # leaves newer failures untouched for both `already_filed=True` and `False`.
    older_ns = after_b["recorded_at_ns"] - 1
    cli._mark_transcript_failure_recovered(
        "antigravity", "conv-race", "key-stale",
        already_filed=True, observed_at_ns=older_ns,
    )
    assert crumb_path.is_file()
    cli._mark_transcript_failure_recovered(
        "antigravity", "conv-race", "key-stale",
        already_filed=False, observed_at_ns=older_ns,
    )
    after_c = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert "recovered_capture_key" not in after_c


def test_clear_capture_error_preserves_unrelated_transcript_failure(
        tmp_path, monkeypatch):
    """#17757 Codex R3 P2: an unrelated `sessions import` success must not
    clear a live `phase="transcript"` failure breadcrumb for another session or
    for a newer failure of the same session."""
    import tortoise.__main__ as cli
    import tortoise.hook_install as hi

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    cli._record_capture_error(
        "antigravity", "session A parse failed",
        session_id="conv-a", phase="transcript",
    )
    rec = json.loads(crumb_path.read_text(encoding="utf-8"))
    older_ns = rec["recorded_at_ns"] - 1
    newer_ns = rec["recorded_at_ns"] + 1

    # Different session, no session, or older observation must preserve it.
    cli._clear_capture_error(
        "antigravity", session_id="conv-b", observed_at_ns=newer_ns
    )
    assert crumb_path.is_file()
    cli._clear_capture_error("antigravity")
    assert crumb_path.is_file()
    cli._clear_capture_error(
        "antigravity", session_id="conv-a", observed_at_ns=older_ns
    )
    assert crumb_path.is_file()

    # Matching session observed at/after the failure clears it.
    cli._clear_capture_error(
        "antigravity", session_id="conv-a", observed_at_ns=newer_ns
    )
    assert not crumb_path.exists()


def test_cross_harness_drain_respects_antigravity_default_idle_window(
        tmp_path, monkeypatch):
    """#17757 Codex R4 P1: an untargeted drain that names NO explicit window
    (e.g. Claude SessionStart) must still respect Antigravity's per-entry 900s
    idle window, while targeted drains and settled entries (>=900s) still file
    immediately."""
    from datetime import datetime

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    from tortoise.capture_spool import (
        PostOutcome,
        Snapshot,
        flush_spool,
        read_spool_meta,
        write_spool_entry,
    )

    root = tmp_path / "spool"
    write_spool_entry(root, Snapshot(
        session_id="ag-live-1",
        turns=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}],
        source="ag-live-1",
        machine_id="m" * 64,
        harness="antigravity",
    ))
    meta = read_spool_meta(root, "ag-live-1")
    updated_ms = datetime.fromisoformat(
        meta["updated_at"].replace("Z", "+00:00")
    ).timestamp() * 1000.0
    posts: list[dict] = []

    def _ok_post(payload: dict) -> PostOutcome:
        posts.append(payload)
        return PostOutcome(ok=True, status=200, body={"extracted": 1})

    # Untargeted drain with no explicit window holds active Antigravity entry.
    s_held = flush_spool(
        root, _ok_post, now=updated_ms + 60_000.0, exclude_session_id="claude-live"
    )
    assert s_held.held_back == 1 and s_held.filed == 0 and posts == []

    # Targeted final flush bypasses the idle floor immediately.
    s_targeted = flush_spool(
        root, _ok_post, now=updated_ms + 60_000.0, only_session_id="ag-live-1"
    )
    assert s_targeted.filed == 1 and len(posts) == 1

    # Fresh entry aged >= 900s files on an untargeted Claude drain.
    write_spool_entry(root, Snapshot(
        session_id="ag-settled-1",
        turns=[{"role": "user", "content": "done"}, {"role": "assistant", "content": "ok"}],
        source="ag-settled-1",
        machine_id="m" * 64,
        harness="antigravity",
    ))
    meta2 = read_spool_meta(root, "ag-settled-1")
    updated2_ms = datetime.fromisoformat(
        meta2["updated_at"].replace("Z", "+00:00")
    ).timestamp() * 1000.0
    s_settled = flush_spool(
        root, _ok_post, now=updated2_ms + 901_000.0, exclude_session_id="claude-live"
    )
    assert s_settled.filed == 1 and len(posts) == 2


def test_stale_failure_writer_cannot_overwrite_newer_failure(
        tmp_path, monkeypatch):
    """#17757 Codex R4 P1: if writer A obtains an older timestamp before
    writer B publishes a newer failure, A acquiring `breadcrumb_lock` second
    must reject its stale write and leave B intact."""
    import contextlib

    import tortoise.__main__ as cli
    import tortoise.hook_install as hi

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    orig_lock = hi.breadcrumb_lock
    older_ns = 1_700_000_000_000_000_000
    newer_ns = older_ns + 500_000
    published = {"done": False}

    @contextlib.contextmanager
    def _interleave_newer_writer(harness: str):
        if not published["done"]:
            published["done"] = True
            with orig_lock(harness):
                crumb_path.parent.mkdir(parents=True, exist_ok=True)
                crumb_path.write_text(json.dumps({
                    "harness": harness,
                    "detail": "newer failure B",
                    "kind": hi.KIND_CAPTURE_FAILURE,
                    "session_id": "conv-b",
                    "recorded_at": "2026-12-29T00:00:00Z",
                    "recorded_at_ns": newer_ns,
                    "phase": "transcript",
                }), encoding="utf-8")
        with orig_lock(harness):
            yield

    monkeypatch.setattr(hi, "breadcrumb_lock", _interleave_newer_writer)
    cli._record_capture_error(
        "antigravity", "older failure A",
        session_id="conv-a", phase="transcript", observed_at_ns=older_ns,
    )
    after = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert after["session_id"] == "conv-b", after
    assert after["recorded_at_ns"] == newer_ns, after
    assert after["detail"] == "newer failure B", after


def test_concurrent_drain_before_recovery_stamp_does_not_strand_breadcrumb(
        tmp_path, monkeypatch):
    """#17757 Codex R4 P2: if a drain files the repaired snapshot AFTER
    `_spool_transcript` read `already_filed=False` and BEFORE
    `_mark_transcript_failure_recovered` acquires `breadcrumb_lock`, recovery
    re-reads live spool meta under the lock, sees `_entry_is_filed == True`,
    and unlinks the breadcrumb instead of stamping an already-filed key."""
    from types import SimpleNamespace

    import tortoise.__main__ as cli
    import tortoise.capture_spool as spool
    import tortoise.hook_install as hi

    home = tmp_path / "home"
    spool_root = tmp_path / "spool"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
    monkeypatch.setattr(cli, "_project_routing_for_capture", lambda: None)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    transcript = tmp_path / "race-recover.jsonl"
    conv_id = "conv-recover-race"
    transcript.write_text("{corrupt\n", encoding="utf-8")
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(transcript), harness="antigravity", session_id=conv_id, model=None
    )) == 0
    assert crumb_path.is_file()

    transcript.write_text(_antigravity_turns(("Q1", "A1")), encoding="utf-8")
    orig_mark = cli._mark_transcript_failure_recovered
    drained = {"filed": 0}

    def _drain_then_mark(*args, **kwargs):
        s = spool.flush_spool(
            spool_root,
            lambda _p: spool.PostOutcome(ok=True, status=200, body={"extracted": 1}),
            now=time.time() * 1000.0 + 1_000_000.0,
        )
        drained["filed"] += s.filed
        # Drain ran before recovery stamped recovered_capture_key, so crumb survived.
        assert crumb_path.is_file()
        return orig_mark(*args, **kwargs)

    monkeypatch.setattr(cli, "_mark_transcript_failure_recovered", _drain_then_mark)
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(transcript), harness="antigravity", session_id=conv_id, model=None
    )) == 0
    assert drained["filed"] == 1
    assert not crumb_path.exists(), (
        "recovery stamped an already-filed key and stranded the breadcrumb")


def test_clear_capture_error_handles_invalid_utf8_breadcrumb(
        tmp_path, monkeypatch):
    """#17757 Codex R4 P2: invalid UTF-8 bytes in the breadcrumb file must
    never raise `UnicodeDecodeError` out of `_clear_capture_error`."""
    import tortoise.__main__ as cli
    import tortoise.hook_install as hi

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)
    crumb_path.parent.mkdir(parents=True, exist_ok=True)
    crumb_path.write_bytes(b"\xff")

    cli._clear_capture_error("antigravity", session_id="a")
    assert not crumb_path.exists()


def test_spool_transcript_forwards_observed_at_ns_on_parse_failure(
        tmp_path, monkeypatch):
    """#17757 Codex R5 P1: a delayed transcript parse failure for session A
    must forward `_transcript_observed_at_ns` into `_record_capture_error` so a
    newer failure published for session B while A was parsing survives."""
    from types import SimpleNamespace

    import tortoise.__main__ as cli
    import tortoise.hook_install as hi
    import tortoise.session_import as si

    home = tmp_path / "home"
    spool_root = tmp_path / "spool"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
    monkeypatch.setattr(cli, "_project_routing_for_capture", lambda: None)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    transcript = tmp_path / "older.jsonl"
    transcript.write_text("{placeholder\n", encoding="utf-8")

    def _delayed_parse_fail(_path: str, _harness: str) -> list[dict]:
        time.sleep(0.01)
        cli._record_capture_error(
            "antigravity", "newer failure",
            session_id="newer", phase="transcript",
        )
        raise ValueError("older parse failed")

    monkeypatch.setattr(si, "parse_transcript", _delayed_parse_fail)
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(transcript), harness="antigravity", session_id="older", model=None
    )) == 0
    crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert crumb["session_id"] == "newer", crumb
    assert crumb["detail"] == "newer failure", crumb


def test_delayed_parse_failure_cannot_resurrect_after_newer_successful_spool(
        tmp_path, monkeypatch):
    """#17757 Codex R6 P2: when no breadcrumb exists yet, a newer successful
    spool records a per-session `observed_at_ns` watermark in
    `.{harness}.observed` so a delayed parse failure for the same session
    cannot resurrect a stale warning — while later genuine failures for that
    session and older failures for a different session still record."""
    from types import SimpleNamespace

    import tortoise.__main__ as cli
    import tortoise.capture_spool as spool
    import tortoise.hook_install as hi
    import tortoise.session_import as si

    home = tmp_path / "home"
    spool_root = tmp_path / "spool"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
    monkeypatch.setattr(cli, "_project_routing_for_capture", lambda: None)
    crumb_path = hi.breadcrumb_file("antigravity", hi.KIND_CAPTURE_FAILURE)

    transcript = tmp_path / "recover-no-crumb.jsonl"
    transcript.write_text("{malformed\n", encoding="utf-8")
    real_parse = si.parse_transcript
    other_session_old_ns = time.time_ns()

    def _succeed_then_fail_old(path: str, harness: str) -> list[dict]:
        time.sleep(0.01)
        transcript.write_text(_antigravity_turns(("OK", "yes")), encoding="utf-8")
        monkeypatch.setattr(si, "parse_transcript", real_parse)
        try:
            assert cli._cmd_session_spool(SimpleNamespace(
                file=str(transcript), harness="antigravity", session_id="a", model=None
            )) == 0
        finally:
            monkeypatch.setattr(si, "parse_transcript", _succeed_then_fail_old)
        raise ValueError("old")

    monkeypatch.setattr(si, "parse_transcript", _succeed_then_fail_old)
    assert cli._cmd_session_spool(SimpleNamespace(
        file=str(transcript), harness="antigravity", session_id="a", model=None
    )) == 0
    assert not crumb_path.exists(), (
        "delayed failure resurrected a breadcrumb after a newer successful spool")

    # Sidecar must not match `*.json` breadcrumb globs.
    assert list(crumb_path.parent.glob("*.json")) == []

    # Draining the repaired snapshot files cleanly with no lingering warning.
    s = spool.flush_spool(
        spool_root,
        lambda _p: spool.PostOutcome(ok=True, status=200, body={"extracted": 1}),
        now=time.time() * 1000.0 + 1_000_000.0,
    )
    assert s.filed == 1 and not crumb_path.exists()

    # Cross-session isolation: an older failure for session "b" is NOT suppressed.
    cli._record_capture_error(
        "antigravity", "session b old failure",
        session_id="b", phase="transcript", observed_at_ns=other_session_old_ns,
    )
    assert crumb_path.is_file()
    b_crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert b_crumb["session_id"] == "b", b_crumb

    # Later genuine failure for session "a" still records.
    time.sleep(0.01)
    cli._record_capture_error(
        "antigravity", "session a later failure",
        session_id="a", phase="transcript",
    )
    a_crumb = json.loads(crumb_path.read_text(encoding="utf-8"))
    assert a_crumb["session_id"] == "a", a_crumb
    assert a_crumb["detail"] == "session a later failure", a_crumb
