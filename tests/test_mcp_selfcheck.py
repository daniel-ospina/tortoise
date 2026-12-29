"""#14607 — the MCP must load, and a failure must be a NAMED, LOUD verdict.

The defect these tests exist for is not "a config was wrong". It is that a `core`
MCP server sat down **silently** while the only message that surfaced named the
wrong layer (`-32001 invalid or missing Bearer token` for a client that had no
credential, because `${TORTOISE_API_KEY}` expanded to `""`), so an agent working
inside this repo gave up on the product and hand-rolled HTTP instead.

So there are three properties, and each has its own arm here:

1. **The class names the layer** — config, interpolation, spawn, credential,
   transport, auth — and never collapses them (an unreachable endpoint reported as
   an auth problem sends the reader to the wrong file).
2. **An unprobed config is never green** — absence of evidence is an abstention
   (exit 3), not a pass.
3. **The installer's writes are visible, idempotent and reversible**, and it
   refuses to write "reads go through the MCP" while the MCP is down.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tortoise import harness_onboard, mcp_selfcheck


@pytest.fixture(autouse=True)
def sandbox_home(tmp_path, monkeypatch):
    """Never read (or write) the operator's REAL home during these tests.

    `Path.home()` follows `$HOME` on this platform, and the verifier legitimately
    reads the USER-scope config as well as the project one — so an unsandboxed
    test would classify this very machine's fleet config, and the installer's
    `user` scope could write into it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # ⛔ THE SANDBOX MODELS THE BOX, AND THE BOX HAS BOTH pi LOADERS (#14904).
    # `.mcp.json` is read by the `mcp-client` EXTENSION; without its marker pi has
    # only its BUILT-IN loader, which reads `mcp.json` — a different machine, and
    # the whole of #14904. These tests exercise the extension's semantics (the
    # `lazy` tier, per-field merge, `timeoutMs`), so the sandbox declares it.
    # ⛔ THE PLAIN-PI BOX IS EXERCISED IN ANOTHER FILE, not "below" (round 2, P2):
    # this fixture declares the extension for EVERY test in this module, so no test
    # here can reach the `pi-builtin` loader any more. The built-in arm lives in
    # `tests/test_14904_pi_loader_path.py` (`test_a_plain_pi_box_*` and
    # `test_a_value_pi_REJECTS_is_a_DOWN_not_a_green`), which is a `core` row
    # beside this one — a regression in the built-in path is invisible from here.
    ext = home / ".pi" / "agent" / "extensions" / "mcp-client"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// test marker: declares the extension as INSTALLED\n",
                                  encoding="utf-8")
    return home


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    # ⛔ BOUND THE UPWARD WALK. `read_entry` walks to the FILESYSTEM ROOT when the
    # directory is not inside a work tree, so an unbounded `tmp_path` project reads
    # whatever `.mcp.json` sits above `/tmp` — which on this box exists and carries a
    # `tortoise` entry. Measured: `tmp_path` → `/tmp/pytest-of-…`, "FOUND .mcp.json
    # at /tmp", and with an ancestor declaring `lazy: true` an otherwise-correct
    # `effective_tier` assertion flips. The sibling `test_entry_absent_names_every_
    # file_it_read` already hardens itself this way; making it the FIXTURE's job
    # stops each new tier test having to remember.
    (project / ".git").mkdir()
    return project


def _write_config(project: Path, entry: dict) -> Path:
    path = project / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"tortoise": entry}}, indent=2),
                    encoding="utf-8")
    return path


# ── 1 · the class names the layer ────────────────────────────────────────

def test_env_unset_entry_is_the_capture_class(project, monkeypatch):
    """The -32001 root cause, as a class: an `${VAR}` that expands to nothing."""
    monkeypatch.delenv("TORTOISE_TEST_ABSENT_KEY", raising=False)
    _write_config(project, {
        "type": "http",
        "url": "https://api.example.invalid/mcp/",
        "headers": {"Authorization": "Bearer ${TORTOISE_TEST_ABSENT_KEY}"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET
    assert verdict.exit_code == 1
    # The message must name the mechanism AND the server's only possible answer,
    # because that pairing is what tells the reader the fault is the capture.
    assert "$TORTOISE_TEST_ABSENT_KEY" in verdict.line()
    assert "-32001" in verdict.line()
    assert verdict.source.endswith(".mcp.json")


_CRED_IN_BEARER = {
    "type": "http",
    "url": "https://api.example.invalid/mcp/",
    "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"},
}


@pytest.mark.parametrize("config, alias_set, expects_export", [
    # The shipped failure shape: the unset name IS the name the bearer is built
    # from, so the lost expansion lands in `Authorization` and the one-liner is
    # the request's fix.
    (_CRED_IN_BEARER, True, True),
    # Two unset names, the CREDENTIAL second in the expansion's walk order
    # (measured: stdio yields ['TORTOISE_TEST_ABSENT_DIR', 'TORTOISE_API_KEY']).
    # Nothing about a bridge entry's credential is broken — the bridge skips a
    # blank name and falls through — so the sentence stands and the one-liner is
    # NOT prescribed (it would be a false instruction inside a fix).
    ({
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "cwd": "${TORTOISE_TEST_ABSENT_DIR}",
        "env": {"TORTOISE_API_KEY": "${TORTOISE_API_KEY}"},
    }, True, False),
    # The credential appears ONLY outside the bearer, and the bearer interpolates
    # a different unset token: `blank_credential` is true per ENTRY here, so a
    # per-entry gate would prescribe an export that leaves `Authorization: Bearer `
    # still empty — a remedy for a failure it cannot fix. The gate is per
    # CREDENTIAL, so no one-liner.
    ({
        "type": "http",
        "url": "https://api.example.invalid/mcp/",
        "headers": {
            "Authorization": "Bearer ${TORTOISE_TEST_PROXY_TOKEN}",
            "X-Org-Tag": "${TORTOISE_API_KEY}",
        },
    }, True, False),
    # The plain #10605 shape: NEITHER name set, so there is no sibling to name and
    # the verdict must stay the pre-#5200 one — no alias sentence, no one-liner.
    (_CRED_IN_BEARER, False, False),
], ids=["credential-in-bearer", "credential-in-bridge-env",
        "credential-outside-the-bearer", "no-credential-anywhere"])
def test_env_unset_answers_with_the_name_mismatch_when_the_key_exists(
        project, monkeypatch, config, alias_set, expects_export):
    """#5200: the key IS present — under another name the client also accepts.

    The shipped failure: an entry interpolates `${TORTOISE_API_KEY}`, the box
    exports the fleet's `TORTOISE_MCP_API_KEY` instead, and the verdict said only
    "the environment does not set $TORTOISE_API_KEY". True and useless — it reads
    as "no credential here" to an operator holding a valid `tt_` key, which is how
    this issue stayed open while every reader was told the server had rejected
    their credential.

    One behaviour, four shapes: when the key exists under another accepted name,
    the verdict names it and the class (a NAME mismatch); the one-liner that
    names the entry's variable from it is prescribed ONLY where the lost
    expansion actually reaches the bearer, and never names an unrelated unset
    variable. When no accepted name is set, none of it fires.
    """
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_TEST_ABSENT_DIR", raising=False)
    monkeypatch.delenv("TORTOISE_TEST_PROXY_TOKEN", raising=False)
    if alias_set:
        monkeypatch.setenv("TORTOISE_MCP_API_KEY", "tt_alias_present")
    _write_config(project, config)
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET
    line = verdict.line()
    assert "$TORTOISE_API_KEY" in line, line
    if not alias_set:
        assert "the client accepts" not in line, (
            f"no accepted name is set, so there is no sibling to name: {line}")
        assert "export " not in verdict.fix, (
            f"nothing exists to export FROM, so no one-liner may be prescribed: "
            f"{verdict.fix!r}")
    else:
        assert "$TORTOISE_MCP_API_KEY" in line, (
            f"the verdict must name the accepted name that IS set — otherwise a "
            f"reader with a valid key is told only what they lack: {line}")
        assert "NAME mismatch" in line, (
            f"the sentence must name the CLASS it can prove (a name mismatch, not "
            f"a missing credential): {line}")
        assert ("export TORTOISE_API_KEY=" in verdict.fix) is expects_export, (
            f"the one-liner is prescribed only where the lost expansion reaches the "
            f"bearer — expected {expects_export}: {verdict.fix!r}")
        assert "TORTOISE_TEST_ABSENT_DIR=" not in verdict.fix, (
            f"the fix must never prescribe an unrelated unset name: {verdict.fix}")
    # The value never leaks into prose; a name is all the message may carry.
    assert "tt_alias_present" not in line and "tt_alias_present" not in verdict.fix


def test_an_ordinary_unset_variable_is_not_told_a_credential_is_present(
        project, monkeypatch):
    """The alias sentence is scoped to CREDENTIAL names — a workdir is not one."""
    monkeypatch.delenv("TORTOISE_TEST_ABSENT_DIR", raising=False)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present")
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_server"],
        "cwd": "${TORTOISE_TEST_ABSENT_DIR}",
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET
    assert "the client accepts" not in verdict.line(), (
        "an unset working directory must not be answered with 'your key is set "
        f"under another name the client accepts': {verdict.line()}")


def test_entry_absent_names_every_file_it_read(project):
    # ⛔ A git top-level BOUNDS the read walk. Without one the walk runs to the
    # filesystem root (it mirrors the `mcp-client` extension), so on a box where an
    # unrelated `/tmp/.mcp.json` exists — pytest's own `tmp_path` lives under `/tmp`
    # — this arm classified THAT file (`env-unset`) instead of this project. The
    # bound is what makes the `entry-absent` claim about this project rather than
    # about the host.
    (project / ".git").mkdir(exist_ok=True)   # the fixture bounds it; kept for intent
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENTRY_ABSENT
    assert "read:" in verdict.detail


def test_stdio_command_that_does_not_exist_is_its_own_class(project):
    _write_config(project, {
        "type": "stdio",
        "command": "/nonexistent/14607/python3",
        "args": ["-m", "tortoise.mcp_bridge"],
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING
    assert "/nonexistent/14607/python3" in verdict.detail


def test_missing_cwd_is_its_own_class(project):
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "cwd": "/nonexistent/14607/workdir",
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.CWD_MISSING


def test_interpreter_without_tortoise_importable_is_its_own_class(project, tmp_path):
    """A command that EXISTS and whose module does not import: a distinct layer.

    This is why the written entry names a portable `python3` instead of the
    installer's own virtualenv path — and why the resulting failure had to be
    given a name rather than reported as "command missing".

    ⛔ The command must actually BE a Python interpreter, by name: `/bin/false -c
    "import x"` also exits non-zero, but calling that `python-lacks-tortoise`
    describes the wrong program. `_looks_like_python` now gates the probe, so the
    stub below is named `python3` and refuses the import the way an interpreter
    without the package does.
    """
    fake = tmp_path / "python3"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "ModuleNotFoundError: No module named \'tortoise\'" >&2\n'
        "exit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": str(fake),
        "args": ["-m", "tortoise.mcp_bridge"],
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, verdict.line()
    assert "spawn SUCCEEDS" in verdict.detail


def test_http_entry_with_no_credential_anywhere_is_no_credential(
        project, monkeypatch):
    for name in mcp_selfcheck.CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcp_selfcheck, "CREDENTIAL_FILES", ())
    _write_config(project, {"type": "http", "url": "https://api.example.invalid/mcp/"})
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.NO_CREDENTIAL


# ── 2 · an unprobed config is never green ────────────────────────────────

def test_an_unprobed_entry_is_an_abstention_never_ok(project):
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:1/mcp"},
    })
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED
    assert not verdict.ok
    assert verdict.exit_code == 3, "an abstention must not exit 0"
    assert verdict.line().startswith("Tortoise MCP: UNVERIFIED")


# ── 3 · the live probe separates transport from auth ─────────────────────

class _Refusing(BaseHTTPRequestHandler):
    """An endpoint that answers 401 for everything — the auth-rejected layer."""

    def do_POST(self):
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {
            "code": -32001,
            "message": "Unauthorized: invalid or missing Bearer token."}},
        ).encode())

    def log_message(self, *_args):      # silence the server's own stderr chatter
        pass


@pytest.fixture()
def refusing_endpoint():
    server = HTTPServer(("127.0.0.1", 0), _Refusing)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()


def _dead_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()                        # closed: nothing listens there
    return port


def test_broken_token_is_a_named_loud_failure(refusing_endpoint, monkeypatch):
    """A deliberately-broken credential must be LOUD and SPECIFIC (#14607 §A).

    Not "an endpoint said something": the class is `auth-rejected`, the line says
    the credential was REFUSED, and the exit code is non-zero.
    """
    monkeypatch.setenv("TORTOISE_MCP_URL", refusing_endpoint)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_deliberately-broken-14607")
    verdict = mcp_selfcheck.probe()
    assert verdict.status == mcp_selfcheck.AUTH_REJECTED, verdict.line()
    assert verdict.exit_code == 1
    assert not verdict.ok
    line = verdict.line()
    assert "DOWN [auth-rejected]" in line
    assert "REFUSED" in line
    assert "tt_deliberately-broken-14607" not in line, (
        "the verdict must never echo the credential")


def test_unreachable_endpoint_is_a_transport_class_not_an_auth_verdict(
        monkeypatch):
    """The inversion this module exists to prevent: an outage read as a key fault."""
    monkeypatch.setenv("TORTOISE_MCP_URL", f"http://127.0.0.1:{_dead_port()}/mcp")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present-but-unreachable-14607")
    verdict = mcp_selfcheck.probe()
    assert verdict.status == mcp_selfcheck.UNREACHABLE, verdict.line()
    assert "TRANSPORT failure, not a credential one" in verdict.line()


def test_probe_keeps_the_entry_transport_label(project, monkeypatch):
    """A stdio entry is a bridge to HTTP; the verdict describes what the HARNESS loads."""
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
    })
    monkeypatch.setenv("TORTOISE_MCP_URL", f"http://127.0.0.1:{_dead_port()}/mcp")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.transport == "stdio"
    assert verdict.status == mcp_selfcheck.UNREACHABLE


def test_every_class_in_the_set_is_rendered_distinctly():
    """No two classes may render the same way — a collapsed set is a silent failure."""
    lines = {
        cls: mcp_selfcheck.Verdict(status=cls, detail="d").line()
        for cls in mcp_selfcheck.CLASSES
    }
    assert len(set(lines.values())) == len(mcp_selfcheck.CLASSES)


# ── 4 · the installer: credential-free entry, visible, idempotent, reversible ──

def test_installer_writes_a_credential_free_bridge_entry(project):
    result = harness_onboard.write_config("pi", project)
    assert result.wrote, "the first install must write"
    assert result.diffs, "the diff is shown"
    assert "tortoise-mcp-bridge" in result.diffs[0]
    assert "${" not in result.diffs[0], (
        "the diff must show a credential-FREE entry — an interpolated ${VAR} is "
        "the #14607 capture")
    entry = json.loads((project / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert entry["command"] == "tortoise-mcp-bridge"
    assert entry["args"] == []
    assert "headers" not in entry
    assert "${" not in json.dumps(entry), (
        "the written entry must interpolate NOTHING — that is the #14607 fix")
    assert entry["env"]["TORTOISE_MCP_URL"] == harness_onboard.DEFAULT_MCP_URL


def test_installer_is_idempotent(project):
    harness_onboard.write_config("pi", project)
    before = (project / ".mcp.json").read_text()
    second = harness_onboard.write_config("pi", project)
    assert not second.wrote and not second.diffs
    assert (project / ".mcp.json").read_text() == before


def test_installer_preserves_the_rest_of_the_file_byte_for_byte(project):
    """A merge, not a rewrite: unrelated entries and their formatting survive."""
    original = (
        '{\n'
        '  "mcpServers": {\n'
        '    "other": {"command": "npx", "purpose": "keep my \\u2014 escaping"},\n'
        '    "tortoise": {"type": "http", "url": "https://api.example.invalid/mcp/"}\n'
        '  }\n'
        '}\n'
    )
    path = project / ".mcp.json"
    path.write_text(original, encoding="utf-8")
    harness_onboard.write_config("pi", project)
    after = path.read_text(encoding="utf-8")
    assert '"keep my \\u2014 escaping"' in after, (
        "an unrelated entry was reformatted — the installer must splice, not dump")
    assert "tortoise-mcp-bridge" in after


def test_a_FIRST_install_splices_into_an_existing_config_byte_for_byte(project):
    """The COMMON path: another server exists, `tortoise` does not yet.

    `_splice_entry` used to return "" whenever the entry was absent, so the first
    install fell through to `json.dumps(whole document)` — measured: a config
    holding another server came back with its `\\u2014` escape expanded and its
    `unrelated` object re-flowed, which is precisely the reformat `write_config`'s
    own docstring promises never to do. The upgrade path had a row; this one did
    not, so the promise was pinned on the path that already worked.
    """
    original = (
        '{\n'
        '  "mcpServers": {\n'
        '    "other": {"command": "npx", "purpose": "keep my \\u2014 escaping"}\n'
        '  },\n'
        '  "unrelated": {"deep": [1,2,3]}\n'
        '}\n'
    )
    path = project / ".mcp.json"
    path.write_text(original, encoding="utf-8")

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    after = path.read_text(encoding="utf-8")
    assert '"other": {"command": "npx", "purpose": "keep my \\u2014 escaping"}' in after, (
        "an unrelated entry was reformatted — a FIRST install must splice, not dump")
    assert '"unrelated": {"deep": [1,2,3]}' in after, (
        "an unrelated top-level member lost its bytes")
    assert "tortoise-mcp-bridge" in after
    parsed = json.loads(after)
    assert parsed["mcpServers"]["other"]["purpose"] == "keep my \u2014 escaping"
    assert parsed["unrelated"] == {"deep": [1, 2, 3]}


def test_the_spliced_entry_keeps_the_FILES_own_indentation(project):
    """The dumped entry is re-indented to the file, on BOTH paths.

    Without this the spliced value is valid JSON at column 0 — which the round-trip
    guard cannot see, because the parse is identical. Measured by a fresh reviewer:
    deleting the indentation shift (`indent = ""`) left the whole suite green.
    4-space here rather than the default 2, so a hard-coded width would also fail.
    """
    # upgrade path: the member being replaced already has the file's indent
    path = project / "upgrade.mcp.json"
    path.write_text('{\n    "mcpServers": {\n        "tortoise": {"type": "http"}\n    }\n}\n',
                    encoding="utf-8")
    after = harness_onboard._splice_entry(
        path.read_text(encoding="utf-8"), "tortoise",
        {"type": "stdio", "args": ["-m", "tortoise.mcp_bridge"]})
    assert '\n          "type": "stdio"' in after, (
        f"the replacement lost the file's indentation (member 8 spaces, value 10):\n{after}")
    assert '\n            "-m"' in after, (
        "nested members must be the value's indent plus two, not column 0")

    # insert path: the member is NEW, so the indent comes from the file's siblings
    inserted = harness_onboard._splice_entry(
        '{\n    "mcpServers": {\n        "other": {"a": 1}\n    }\n}\n',
        "tortoise", {"type": "stdio", "args": ["-m", "tortoise.mcp_bridge"]})
    assert '\n        "tortoise": {' in inserted, (
        f"the inserted member did not adopt the sibling's indent:\n{inserted}")
    assert '\n          "type": "stdio"' in inserted, inserted


def test_a_CRLF_config_keeps_its_line_endings_through_the_install(project):
    """A CRLF config must not come back all-LF while the diff shows a one-member change.

    `Path.read_text` applies universal-newline translation, so `before` was already LF
    before the splice AND the diff were computed: measured pre-fix on this fixture, 6
    `\r` in / 0 out, and a diff with no `\r` in it — the whole file's line endings
    changed under a diff that appeared to approve one member. That is the reformat the
    installer promises never to make, hidden by the very diff shown to justify it.
    """
    original = ('{\r\n'
                '  "mcpServers": {\r\n'
                '    "other": {"a": 1}\r\n'
                '  },\r\n'
                '  "keep": "x"\r\n'
                '}\r\n')
    path = project / ".mcp.json"
    path.write_bytes(original.encode("utf-8"))

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    after = path.read_bytes().decode("utf-8")
    assert "\n" not in after.replace("\r\n", ""), (
        f"the install flattened the file's line endings:\n{after!r}")
    assert '    "other": {"a": 1}' in after, "an unrelated member's bytes changed"
    assert '  "keep": "x"\r\n' in after, "an unrelated top-level member's bytes changed"
    assert "tortoise-mcp-bridge" in after
    assert json.loads(after)["mcpServers"]["other"] == {"a": 1}
    assert "\r" in "".join(result.diffs), (
        "the diff is not computed from the file's real bytes, so a reader approving it "
        "cannot see what happened to the line endings")


def test_a_CRLF_config_with_an_existing_entry_is_spliced_not_flattened(project):
    """The UPGRADE path has the same read, so it needs the same pin."""
    original = ('{\r\n  "mcpServers": {\r\n    "tortoise": {"type": "http"}\r\n  }\r\n}\r\n')
    path = project / ".mcp.json"
    path.write_bytes(original.encode("utf-8"))

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    after = path.read_bytes().decode("utf-8")
    assert "\n" not in after.replace("\r\n", ""), f"flattened to LF:\n{after!r}"
    assert '"type": "http"' not in after, "the stale entry was not replaced"
    assert "tortoise-mcp-bridge" in after


def test_the_fallback_says_WHY_the_document_could_not_be_spliced(project):
    """When there is NO `mcpServers` object, the fallback names THAT — not a layout.

    The shared-closing-brace layout used to land here too and the message was false
    over it (the object was present), so the layout is now spliced instead (see the
    row above). What still falls back is a file with no spliceable TOP-LEVEL
    `mcpServers` object — absent, nested only (`~/.claude.json`'s
    `projects.<path>.mcpServers`), or its FIRST duplicate is not an object — and
    that is what the sentence must say. See the two rows below for the duplicates
    and the nested shape.
    """
    original = '{\n  "unrelated": {"a": 1}\n}\n'
    path = project / ".mcp.json"
    path.write_bytes(original.encode("utf-8"))

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    assert "tortoise-mcp-bridge" in path.read_text(encoding="utf-8")
    said = " ".join(result.actions)
    assert "no `mcpServers` object this installer can splice" in said, (
        f"the fallback's stated reason does not name the shape: {result.actions}")
    assert "no `mcpServers` object to merge into" not in said, (
        f"the old wording blamed a missing object it could not be sure of: {result.actions}")


def test_the_FALLBACK_re_dump_preserves_CRLF(project):
    """The re-dump branch has its own line-ending duty — and nothing pinned it.

    Both CRLF config rows above take the SPLICE path; this is the branch that
    REPLACES the document, where `json.dumps` emits LF by construction. A CRLF
    file with no `mcpServers` object is the shape that reaches it. Measured by a
    fresh reviewer at `a5f3b3b9`: reverting the `.replace("\n", nl)` here left the
    suite green while a CRLF config came back all-LF.
    """
    original = ('{\r\n'
                '  "unrelated": {"a": 1}\r\n'
                '}\r\n')
    path = project / ".mcp.json"
    path.write_bytes(original.encode("utf-8"))

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    after = path.read_bytes().decode("utf-8")
    assert "\n" not in after.replace("\r\n", ""), (
        f"the re-dump flattened the file's line endings:\n{after!r}")
    assert after.count("\r") >= original.count("\r"), (
        f"a CRLF document lost terminators through the fallback:\n{after!r}")
    assert json.loads(after)["unrelated"] == {"a": 1}
    assert "tortoise-mcp-bridge" in after


def test_the_fallback_message_is_TRUE_for_a_duplicate_mcpservers_key(project):
    """`json.loads` keeps the LAST duplicate key; `_member_span` reads the FIRST.

    So a file with `"mcpServers": [1]` and then `"mcpServers": {"b": …}` resolves to
    an OBJECT under `json.loads` yet cannot be spliced. The fallback's parenthetical
    said "the file has none, or `mcpServers` is not an object" — false on the first
    half for this shape, by the same standard that removed "no `mcpServers` object to
    merge into". The message now says "no TOP-LEVEL `mcpServers` key, or its first
    one is not an object" — TOP-LEVEL because a NESTED-only key also reaches the
    fallback (see the nested row below).
    """
    original = ('{\n'
                '  "mcpServers": [1],\n'
                '  "mcpServers": {"b": {"y": 2}}\n'
                '}\n')
    path = project / ".mcp.json"
    path.write_text(original, encoding="utf-8")
    assert json.loads(original)["mcpServers"] == {"b": {"y": 2}}, (
        "the fixture must resolve to an OBJECT under json.loads, or the message's "
        "falsehood cannot be exercised")

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    said = " ".join(result.actions)
    assert ("the file has no TOP-LEVEL `mcpServers` key, or its first one is "
            "not an object") in said, (
        f"the fallback's stated reason is not true of a duplicate-key file: {said}")
    assert "the file has none" not in said, (
        f"the message denies a key `json.loads` proves is present: {said}")


def test_a_NESTED_mcpservers_cannot_be_spliced_and_the_message_says_TOP_LEVEL(project):
    """`~/.claude.json` keeps its servers under `projects.<path>.mcpServers`.

    The walker starts at the document ROOT, so a file whose only `mcpServers` is
    nested reaches the fallback — while the file demonstrably HAS an `mcpServers`
    key. The message therefore says TOP-LEVEL; without that word it denied a key the
    user can see, on a multi-MB config where "the whole document was re-written" is
    the expensive half. ⛔ `claude` user scope targets exactly this file
    (`mcp_selfcheck.HARNESS_CONFIG_PATHS`), so the shape is reachable, not invented.
    """
    original = ('{\n'
                '  "numStartups": 42,\n'
                '  "projects": {"/home/u/repo": {\n'
                '    "mcpServers": {"fs": {"command": "npx"}}\n'
                '  }}\n'
                '}\n')
    path = project / ".mcp.json"
    path.write_text(original, encoding="utf-8")
    assert original.count('"mcpServers"') == 1, "the fixture must NEST the only occurrence"

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    said = " ".join(result.actions)
    assert "no TOP-LEVEL `mcpServers` key" in said, (
        f"the message must not deny a key the file visibly carries: {said}")
    assert "the file has none" not in said, said
    after = path.read_text(encoding="utf-8")
    assert json.loads(after)["projects"]["/home/u/repo"]["mcpServers"] == {
        "fs": {"command": "npx"}}, "the nested member's bytes changed"
    assert "tortoise-mcp-bridge" in after


def test_the_redump_action_is_WRITTEN_where_the_write_lands(project, tmp_path):
    """The action must not claim a write that did not happen.

    It used to be appended inside the fallback branch, BEFORE the `--dry-run` return
    and BEFORE the backup, so two reachable paths showed "the whole document was
    re-written" over an untouched file: a dry run (`wrote: []`, measured) and a
    backup refusal (one output carrying both "was re-written" and "was NOT
    rewritten"). The message is the installer's only account of what it did.
    """
    project.mkdir(parents=True, exist_ok=True)
    (project / ".git").mkdir(exist_ok=True)
    original = '{\n  "unrelated": {"a": 1}\n}\n'
    path = project / ".mcp.json"

    # ── dry run: planned wording, and the file untouched
    path.write_text(original, encoding="utf-8")
    result = harness_onboard.write_config("pi", project, dry_run=True)
    assert not result.wrote
    assert path.read_text(encoding="utf-8") == original
    said = " ".join(result.actions)
    assert "WILL be re-written" in said and "nothing was written" in said, said
    assert "was re-written" not in said.replace("WILL be re-written", ""), (
        f"a dry run claimed the document WAS written: {said}")

    # ── backup refusal: a REFUSAL, and no claim of a write
    home = tmp_path / "ro"
    home.mkdir()
    (home / ".git").mkdir()
    ro = home / ".mcp.json"
    ro.write_text(original, encoding="utf-8")
    ro.chmod(0o600)
    home.chmod(0o500)                      # creation of the backup must fail
    try:
        refused = harness_onboard.write_config("pi", home)
    finally:
        home.chmod(0o700)
    assert refused.refusals, "an unprotectable backup must be a REFUSAL"
    assert not refused.wrote
    assert not [a for a in refused.actions if "re-written" in a], (
        f"the abandoned write was still reported as done: {refused.actions}")
    assert ro.read_text(encoding="utf-8") == original


def test_a_CRLF_instruction_file_keeps_its_line_endings(project):
    """Installing the two sentences must not rewrite the user's own AGENTS.md endings."""
    target = project / "AGENTS.md"
    original = b"# House rules\r\n\r\nKeep this line.\r\n"
    target.write_bytes(original)

    harness_onboard.write_instructions("pi", project)

    after = target.read_bytes().decode("utf-8")
    assert "\n" not in after.replace("\r\n", ""), f"flattened to LF:\n{after!r}"
    assert "Keep this line.\r\n" in after
    assert "Reads go through the Tortoise MCP" in after

    harness_onboard.remove_instructions("pi", project)

    back = target.read_bytes().decode("utf-8")
    assert "\n" not in back.replace("\r\n", ""), f"uninstall flattened to LF:\n{back!r}"
    assert "Keep this line.\r\n" in back, "the user's own line was lost"
    assert harness_onboard.BEGIN_MARK not in back
    assert back.encode("utf-8") == original, (
        f"the install/uninstall round trip was not byte-identical:\n{back.encode()!r}")


def test_a_SHARED_closing_brace_layout_is_spliced_not_re_dumped(project):
    """The hand-written shape where the last value's `}` shares the object's line.

    `_insert_member` used to BAIL on this (`"other": {"a": 1}}`), so the first
    install fell back to a whole-document dump — and the action message then said
    the file had "no `mcpServers` object", which was false: the object was right
    there holding a sibling. The brace is now the insertion point, and the row
    asserts BOTH halves: the sibling's bytes survive and no re-dump is reported.
    """
    original = ('{\n  "mcpServers": {\n'
                '    "playwright": {"command": "npx", "args": ["-y", "x"]}}\n}\n')
    path = project / ".mcp.json"
    path.write_text(original, encoding="utf-8")

    result = harness_onboard.write_config("pi", project)

    assert result.wrote, result.refusals
    after = path.read_text(encoding="utf-8")
    assert '"playwright": {"command": "npx", "args": ["-y", "x"]}' in after, (
        "the sibling's bytes were reformatted — this layout must splice too")
    assert not [a for a in result.actions if "re-written" in a], (
        f"a re-dump was reported for a layout that can be spliced: {result.actions}")
    parsed = json.loads(after)
    assert parsed["mcpServers"]["playwright"] == {
        "command": "npx", "args": ["-y", "x"]}
    assert parsed["mcpServers"]["tortoise"]["command"] == "tortoise-mcp-bridge"
    assert parsed["mcpServers"]["tortoise"]["args"] == []

    # ⛔ The two fixes INTERSECT here: this layout splices, and every inserted line
    # uses the document's own terminator, so a CRLF config must stay CRLF.
    crlf = ('{\r\n  "mcpServers": {\r\n'
            '    "playwright": {"command": "npx", "args": ["-y", "x"]}}\r\n}\r\n')
    spliced_crlf = harness_onboard._splice_entry(
        crlf, "tortoise", {"type": "stdio", "args": ["-m", "tortoise.mcp_bridge"]})
    assert "\n" not in spliced_crlf.replace("\r\n", ""), (
        f"an inserted line used LF in a CRLF document:\n{spliced_crlf!r}")
    assert json.loads(spliced_crlf)["mcpServers"]["tortoise"]["args"] == [
        "-m", "tortoise.mcp_bridge"]


def test_installer_refuses_an_unparseable_config(project):
    path = project / ".mcp.json"
    path.write_text("{ not json", encoding="utf-8")
    result = harness_onboard.write_config("pi", project)
    assert not result.wrote
    assert any("refusing" in r for r in result.refusals)
    assert path.read_text(encoding="utf-8") == "{ not json", "it must not clobber"


def test_instruction_block_is_written_once_and_is_reversible(project):
    target = project / "AGENTS.md"
    target.write_text("# House rules\n\nKeep this line.\n", encoding="utf-8")

    first = harness_onboard.write_instructions("pi", project)
    assert first.wrote and first.diffs
    text = target.read_text(encoding="utf-8")
    assert text.count(harness_onboard.BEGIN_MARK) == 1
    assert "Keep this line." in text, "the user's own text must survive"
    assert "Reads go through the Tortoise MCP" in text
    assert "product defect" in text

    second = harness_onboard.write_instructions("pi", project)
    assert not second.wrote, "a second run must write nothing"
    assert target.read_text(encoding="utf-8") == text

    harness_onboard.remove_instructions("pi", project)
    restored = target.read_text(encoding="utf-8")
    assert harness_onboard.BEGIN_MARK not in restored
    assert "Keep this line." in restored
    assert "Reads go through the Tortoise MCP" not in restored


def test_instructions_are_refused_while_the_mcp_is_down(project, monkeypatch):
    """The AX point: never instruct an agent to use a door that does not open."""
    monkeypatch.setenv("TORTOISE_MCP_URL", f"http://127.0.0.1:{_dead_port()}/mcp")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    result = harness_onboard.onboard("pi", project_dir=project, hooks=False)
    assert not result.ok
    assert not (project / "AGENTS.md").exists()
    assert any("NOT written" in r for r in result.refusals)


def test_a_dry_run_shows_the_instruction_diff_without_writing(project, monkeypatch):
    """Acceptance #C: the diff is SHOWN — a dry run is how a user asks for it."""
    monkeypatch.setenv("TORTOISE_MCP_URL", f"http://127.0.0.1:{_dead_port()}/mcp")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    result = harness_onboard.onboard("pi", project_dir=project, hooks=False,
                                     dry_run=True)
    assert result.diffs, "a dry run must still produce the diff"
    assert not (project / "AGENTS.md").exists()
    assert not (project / ".mcp.json").exists()
    assert any("SHOWN ONLY" in r for r in result.refusals)


def test_onboard_writes_instructions_only_after_verification(project, tmp_path, monkeypatch):
    """The green path: a verified endpoint installs the sentences."""
    import os

    bin_dir = tmp_path / "bridge-bin"
    bin_dir.mkdir()
    bridge_script = bin_dir / "tortoise-mcp-bridge"
    bridge_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n",
        encoding="utf-8",
    )
    bridge_script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
        result = harness_onboard.onboard("pi", project_dir=project, hooks=False)
    finally:
        server.shutdown()
        server.server_close()
    assert result.ok, result.verdict.line() if result.verdict else "no verdict"
    assert (project / "AGENTS.md").exists()
    assert harness_onboard.BEGIN_MARK in (project / "AGENTS.md").read_text()


class _Ok(BaseHTTPRequestHandler):
    """A minimal endpoint that answers an MCP `initialize` + `tools/list`."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        method = payload.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "tortoise", "version": "test"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "tortoise_discover_tools",
                                 "description": "discover tools",
                                 "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


# ── 5 · a nested `${A:-${B}}` default is expanded with BRACE BALANCE ─────
#
# Both arms below red on the `[^}]*` group this used to use, and the second is
# the one that matters: the classifier named the WRONG LAYER on this repo's own
# recorded config shape (`docs/evidence/14607-mcp-not-loaded.md`), sending the
# reader to replace an interpreter when the fault was an unset variable.

def test_a_nested_default_expands_instead_of_leaking_its_braces(monkeypatch):
    """`${A:-${B}/x}` must resolve to a real path, and must report what it lost."""
    monkeypatch.delenv("TORTOISE_HOME_14607", raising=False)
    value, unset = mcp_selfcheck._expand(
        "${TORTOISE_HOME_14607:-${HOME}/Documents/GitHub/tortoise}")
    assert value == f"{Path.home()}/Documents/GitHub/tortoise"
    assert "${" not in value, f"the expansion leaked an unexpanded expression: {value!r}"
    # A usable default is not a lost variable: the entry CAN be built.
    assert unset == []


def test_a_nested_default_with_nothing_set_names_every_lost_variable(monkeypatch):
    """The unset list is the payload — a nested default must not swallow the name."""
    monkeypatch.delenv("OUTER_14607", raising=False)
    monkeypatch.delenv("INNER_14607", raising=False)
    value, unset = mcp_selfcheck._expand("${OUTER_14607:-${INNER_14607}}")
    assert value == ""
    assert unset == ["INNER_14607", "OUTER_14607"]


def test_the_repos_own_nested_config_shape_is_not_diagnosed_as_a_bad_interpreter(
        project, monkeypatch):
    """The defect, end to end: a MANGLED expression must never reach the verdict."""
    monkeypatch.delenv("TORTOISE_HOME_14607", raising=False)
    _write_config(project, {
        "type": "stdio",
        "command": "${TORTOISE_HOME_14607:-${HOME}/not-here-14607/.venv/bin/python3}",
        "args": ["-m", "tortoise.mcp_bridge"],
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING
    assert "${" not in verdict.detail, (
        "the verdict quotes an unexpanded/mangled expression — it is reasoning "
        f"about a string that is not the path: {verdict.detail!r}")
    assert f"{Path.home()}/not-here-14607" in verdict.detail, (
        "the verdict must name the path it actually checked")


# ── 6 · the probe grades the endpoint the ENTRY names ────────────────────
#
# `tortoise onboard --url http://localhost:8000/mcp` writes the target into the
# entry's `env`, while `mcp_client.mcp_url()` reads the CALLING SHELL. Grading the
# shell's endpoint is wrong in both directions: OK while the entry points at a
# dead local endpoint (a FALSE PASS in the verifier), and a transport/auth verdict
# about a host the harness never contacts.

def test_the_probe_grades_the_endpoint_the_entry_names(
        project, refusing_endpoint, monkeypatch):
    """A dead endpoint in the ENTRY wins over a LIVE one in the shell.

    The shell's endpoint here is a real server that REFUSES the credential, so
    grading it would produce `auth-rejected`. The entry's endpoint is closed, so
    `endpoint-unreachable` is the verdict only when the ENTRY was graded.
    """
    dead = f"http://127.0.0.1:{_dead_port()}/mcp"
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": dead},
    })
    monkeypatch.setenv("TORTOISE_MCP_URL", refusing_endpoint)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present-but-wrong-endpoint-14607")
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.UNREACHABLE, verdict.line()
    assert dead in verdict.line(), (
        "the verdict must say WHICH endpoint it graded — otherwise a green is "
        f"about an unnamed host: {verdict.line()!r}")


def test_declared_endpoint_follows_the_DISPATCHED_transport(project):
    """An http entry is contacted over `url`; `env` is read only by the stdio branch.

    ⛔ The previous version of this arm pinned `env` winning for an http entry,
    which is the opposite of what the harness does (`connectServer` reads
    `url`/`headers`/`oauth`; `env` belongs to `buildMcpServerEnv`). That order made
    `--live` grade a host the entry never contacts.
    """
    _write_config(project, {
        "type": "http",
        "url": "https://url-wins-14607.invalid/mcp",
        "env": {"TORTOISE_MCP_URL": "https://env-ignored-14607.invalid/mcp"},
    })
    assert (mcp_selfcheck.declared_endpoint("pi", project_dir=project)
            == "https://url-wins-14607.invalid/mcp")


def test_declared_endpoint_reads_env_for_a_stdio_entry(project):
    """The bridge is a stdio shim: its target IS `env.TORTOISE_MCP_URL`."""
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:9999/mcp"},
    })
    assert (mcp_selfcheck.declared_endpoint("pi", project_dir=project)
            == "http://127.0.0.1:9999/mcp")


def test_declared_endpoint_is_none_for_a_bare_stdio_entry(project):
    """No declared endpoint ⇒ the client's own resolution is the right answer."""
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
    })
    assert mcp_selfcheck.declared_endpoint("pi", project_dir=project) is None


def test_a_local_stdio_server_is_not_proved_by_an_http_call(
        project, auth_endpoint, monkeypatch):
    """⛔ A LOCAL stdio SERVER IS NOT THE BRIDGE — a green here is about another host.

    `declared_endpoint` is None for EVERY bare stdio entry, so the probe fell back
    to the CLIENT-resolved endpoint in the operator's shell: a self-hosted entry
    (`python -m tortoise.mcp_server`, whose own server may point at a dead port)
    came back `OK (…, stdio): live call succeeded`, graded about an endpoint the
    entry never contacts. `onboard` reads `verdict.exit_code`, so that green also
    licensed writing the "reads go through the MCP" sentences on an install
    nothing proved. Only the bridge is a stdio→HTTP shim an HTTP call can grade.
    """
    monkeypatch.setenv("TORTOISE_MCP_URL", auth_endpoint)
    monkeypatch.setenv("TORTOISE_API_KEY", RIGHT_KEY_14607)
    # The static pass must reach `resolves-unprobed` for this test to exercise the
    # LIVE-upgrade decision, so the interpreter check is stubbed to "imports fine"
    # (this box's own `tortoise.mcp_server` cannot import — `fastmcp` is absent — and
    # that is a DIFFERENT, correct verdict: `server-error`, pinned separately below).
    monkeypatch.setattr(mcp_selfcheck, "_missing_module", lambda *a, **k: "")
    _write_config(project, {
        "command": "python3",
        "args": ["-m", "tortoise.mcp_server"],
        "env": {"TORTOISE_DB_URI": "docker://:pw@127.0.0.1:1/none"},
    })
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.exit_code == 3, (
        "a local stdio server cannot be proved by an HTTP call, so this must be "
        "an abstention — never a green: " + verdict.line())
    assert not verdict.ok


def test_an_import_failure_that_is_not_a_missing_module_is_not_told_to_install(
        project, monkeypatch):
    """⛔ NOT EVERY IMPORT FAILURE IS A MISSING PACKAGE.

    `python -c "import tortoise.mcp_server"` exits non-zero on an interpreter that
    HAS tortoise whenever the module refuses to load at import time (measured: the
    local stdio server raises on a hosted `TORTOISE_API_KEY`; on this box it raises
    because `fastmcp` is absent). Reporting that as `python-lacks-tortoise` and
    prescribing "install tortoise" sent the reader to install a package they
    already had — the wrong-layer remedy this module exists to remove.
    """
    monkeypatch.setattr(mcp_selfcheck, "_missing_module",
                        lambda *a, **k: "RuntimeError: TORTOISE_API_KEY is the "
                                        "hosted/cloud key — it is not used by local stdio MCP")
    _write_config(project, {
        "command": "python3",
        "args": ["-m", "tortoise.mcp_server"],
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.SERVER_ERROR, verdict.line()
    assert "install tortoise" not in verdict.line(), (
        "the interpreter has tortoise; this remedy is for a different failure: "
        + verdict.line())
    assert "hosted/cloud key" in verdict.line(), (
        "the child's own cause must be carried through: " + verdict.line())


def test_the_bridge_is_still_proved_by_an_http_call(
        project, auth_endpoint, monkeypatch):
    """The other half: the bridge IS a stdio→HTTP shim, so the probe still grades it."""
    monkeypatch.setenv("TORTOISE_API_KEY", RIGHT_KEY_14607)
    monkeypatch.delenv("TORTOISE_MCP_URL", raising=False)
    _write_config(project, {
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": auth_endpoint},
    })
    assert mcp_selfcheck._forwards_over_http("pi", project_dir=project) is True
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.ok, verdict.line()


# ── 7 · the probe runs under the CHILD'S environment, not the shell's ────
#
# The installed shape is: the harness spawns `python3 -m tortoise.mcp_bridge`
# with the entry's `env` MERGED over its own environment (MCP stdio transport),
# so the child resolves endpoint AND credential from the entry's
# `TORTOISE_MCP_URL` and they agree. A probe that grades the entry's URL while
# the CLIENT resolves the credential from the operator's shell manufactures a
# co-source conflict the child never has, withholds the bearer, and reports
# `DOWN` about `localhost:8000` — a host the entry never names — for a config
# that works. That is the DEFAULT install on any box with `TORTOISE_API_KEY`
# exported, i.e. the one path this change is for.

RIGHT_KEY_14607 = "tt_right_key_14607"


class _AuthOk(BaseHTTPRequestHandler):
    """An endpoint that answers MCP only for `Bearer <RIGHT_KEY_14607>`."""

    def _refuse(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
            "code": -32001,
            "message": "Unauthorized: invalid or missing Bearer token."}},
        ).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.headers.get("Authorization") != f"Bearer {RIGHT_KEY_14607}":
            return self._refuse()
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        method = payload.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "tortoise", "version": "test"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "tortoise_discover_tools",
                                 "description": "discover tools",
                                 "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def auth_endpoint():
    server = HTTPServer(("127.0.0.1", 0), _AuthOk)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()


class _NoTools(BaseHTTPRequestHandler):
    """An endpoint that completes the MCP handshake and advertises ZERO tools."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        method = payload.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "tortoise", "version": "test"}}
        elif method == "tools/list":
            result = {"tools": []}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def tool_less_endpoint():
    server = HTTPServer(("127.0.0.1", 0), _NoTools)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()


class _ForeignTools(BaseHTTPRequestHandler):
    """An endpoint that completes the handshake and advertises SOMEBODY ELSE's tool."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        method = payload.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "not-tortoise", "version": "test"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "foo_bar",
                                 "description": "somebody else's tool",
                                 "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def foreign_tool_endpoint():
    server = HTTPServer(("127.0.0.1", 0), _ForeignTools)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()


def test_a_handshake_with_zero_tools_is_a_failure_not_a_pass(
        tool_less_endpoint, monkeypatch):
    """⛔ THE SYMPTOM ARRIVING THROUGH A HEALTHY TRANSPORT.

    `initialize` and `tools/list` both succeed; the list is EMPTY. The harness
    then loads a server exposing no `tortoise_*` tool — issue #14607's own
    symptom — while every earlier layer (transport, credential, handshake) tells
    the truth. Grading that `OK` is the fail-open this module exists to remove, so
    the verdict is a DOWN with a non-zero exit, and its class is `server-error`:
    the endpoint ANSWERED, with something unusable.
    """
    monkeypatch.setenv("TORTOISE_MCP_URL", tool_less_endpoint)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present-but-useless-14607")
    verdict = mcp_selfcheck.probe()
    assert verdict.status == mcp_selfcheck.SERVER_ERROR, verdict.line()
    assert not verdict.ok
    assert verdict.exit_code == 1
    assert "0 tool(s)" in verdict.line(), (
        "the verdict must name what was found, not just which class it is")
    assert "DOWN [server-error]" in verdict.line()


def test_an_entry_supplied_credential_is_graded_as_the_entry_names_it(
        project, auth_endpoint, monkeypatch):
    """The probe sends the ENTRY's bearer — and a refusal of it is `auth-rejected`.

    Two defects in one place, both measured before this test existed: the probe
    resolved the credential from the SHELL (so an entry naming a different key was
    graded with an unrelated one), and `_FixedBearer` never recorded what it sent,
    so the classifier re-resolved the shell and reported a REJECTED entry key as
    `no-credential` — "supply one" — while the key was already in the config. The
    class for one entry must not depend on whether some other variable happens to
    be exported.
    """
    for name in mcp_selfcheck.CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcp_selfcheck, "CREDENTIAL_FILES", ())
    _write_config(project, {
        "type": "http",
        "url": auth_endpoint,
        "headers": {"Authorization": "Bearer tt_revoked_14607"},
    })
    endpoint = mcp_selfcheck.declared_endpoint("pi", project_dir=project)
    verdict = mcp_selfcheck.probe(url=endpoint, token="tt_revoked_14607")
    assert verdict.status == mcp_selfcheck.AUTH_REJECTED, (
        "a credential WAS sent (the entry's own) and the server refused it — this "
        "is an auth verdict, never `no-credential`: " + verdict.line())
    assert "supply one" not in verdict.line()

    accepted = mcp_selfcheck.probe(url=endpoint, token=RIGHT_KEY_14607)
    assert accepted.ok, accepted.line()


def test_a_server_advertising_someone_elses_tools_is_not_a_pass(
        foreign_tool_endpoint, monkeypatch):
    """THE SAME FAIL-OPEN, ONE CASE OVER: the count is not the surface.

    A server that completes the handshake and advertises tools that are NOT
    `tortoise_*` leaves the agent with exactly the symptom #14607 is about — no
    `tortoise_*` tool to call — while a count-based verdict says `OK — 1 tools
    registered` and `onboard` writes the two "reads go through the MCP" sentences
    on it. The product registers every MCP tool behind the `tortoise_` prefix
    (`TOOL_REGISTRY`), so that prefix is what the probe grades.
    """
    monkeypatch.setenv("TORTOISE_MCP_URL", foreign_tool_endpoint)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present-but-foreign-14607")
    verdict = mcp_selfcheck.probe()
    assert verdict.status == mcp_selfcheck.SERVER_ERROR, verdict.line()
    assert not verdict.ok
    assert verdict.exit_code == 1
    assert "tortoise_*" in verdict.line(), (
        "the verdict must say what is missing, by name: " + verdict.line())


def test_the_default_install_verifies_although_the_shell_declares_no_endpoint(
        project, auth_endpoint, monkeypatch):
    """⛔ THE SHAPE THE PR IS FOR: entry names a live endpoint, shell names none.

    Pre-fix this reported `DOWN [server-error]` / `MCP-CREDENTIAL-HOST-MISMATCH`
    about `http://localhost:8000/mcp`: `_BearerProvider` resolved the credential
    from the SHELL (which had no `TORTOISE_MCP_URL`, so the built-in default) while
    the transport dialled the ENTRY's endpoint, so the two disagreed and the
    bearer was withheld. The entry's own `env` is the child's environment, so both
    halves must resolve from it — as this asserts by requiring a live `OK` from an
    endpoint that refuses anything but the exact bearer.
    """
    monkeypatch.delenv("TORTOISE_MCP_URL", raising=False)
    monkeypatch.setenv("TORTOISE_API_KEY", RIGHT_KEY_14607)
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": auth_endpoint},
    })
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.ok, (
        "the entry's endpoint is live and the key is the one it accepts, so this "
        "must verify — a DOWN here is about a host the entry never names:\n"
        + verdict.line())
    assert "localhost:8000" not in verdict.line(), (
        "the verdict must never name an endpoint the entry does not declare")


def test_the_probe_restores_the_shell_endpoint_it_borrowed(
        project, auth_endpoint, monkeypatch):
    """The child-environment window must not leak into the caller's process."""
    monkeypatch.setenv("TORTOISE_API_KEY", RIGHT_KEY_14607)
    monkeypatch.setenv("TORTOISE_MCP_URL", "http://shell-14607.invalid/mcp")
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": auth_endpoint},
    })
    mcp_selfcheck.check("pi", project_dir=project, live=True)
    import os
    assert os.environ.get("TORTOISE_MCP_URL") == "http://shell-14607.invalid/mcp", (
        "the probe left the CHILD's endpoint in this process's environment")


# ── 8 · a nested object that happens to be called `tortoise` ─────────────
#
# `_splice_entry` located the entry with an unanchored regex, so the FIRST
# `"tortoise":` ANYWHERE won — an unrelated object (a profile, a per-project
# entry) was overwritten with the server entry, the harness still had no
# `tortoise` server, and `write_config` reported the file as updated.

def test_an_unrelated_object_named_tortoise_is_never_rewritten(project):
    path = project / ".mcp.json"
    path.write_text(json.dumps({
        "profiles": {"tortoise": {"enabled": False, "note": "my personal profile"}},
        "mcpServers": {"other": {"command": "x"}},
    }, indent=2) + "\n", encoding="utf-8")

    result = harness_onboard.write_config("pi", project)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["profiles"]["tortoise"] == {
        "enabled": False, "note": "my personal profile"}, (
        "an unrelated `tortoise` object was overwritten with the server entry")
    assert written["mcpServers"]["tortoise"]["command"] == "tortoise-mcp-bridge", (
        "the entry must land in `mcpServers` — reporting a write while the harness "
        "still has no tortoise server is the silent-failure class")
    assert written["mcpServers"]["tortoise"]["args"] == []
    assert written["mcpServers"]["other"] == {"command": "x"}, (
        "a sibling server must survive the merge")
    assert result.wrote, "the entry WAS added, so the write must be reported"


def test_a_duplicate_tortoise_key_refuses_RATHER_than_writing_a_divergent_file(project):
    """The splice's ROUND-TRIP guard: byte surgery that parses differently is REFUSED.

    `mcpServers` holding `tortoise` TWICE is the reachable shape. `json.loads` keeps
    the LAST key while the splice rewrites the FIRST occurrence, so the merged text
    parses to a document that is not the one this installer intended to build. That
    must be a refusal with the file untouched — never `wrote:` over a file whose
    parsed content differs from `entry`. Measured by a fresh reviewer at
    `f4c14b0f3616`: `if rewritten != data:` -> `if False:` left the suite green.
    """
    path = project / ".mcp.json"
    original = (
        '{\n  "mcpServers": {\n'
        '    "tortoise": {"type": "stdio", "command": "python3", '
        '"args": ["-m", "old"]},\n'
        '    "tortoise": {"type": "http", "url": "https://old/mcp"}\n'
        '  }\n}\n')
    path.write_text(original, encoding="utf-8")

    result = harness_onboard.write_config("pi", project)

    assert result.refusals, "a divergent round-trip must be a REFUSAL"
    assert not result.wrote, result.wrote
    assert "round-trip" in " ".join(result.refusals), result.refusals
    assert path.read_text(encoding="utf-8") == original, (
        "the file was rewritten even though its text does not round-trip")


def test_the_splice_targets_mcpservers_when_the_name_appears_twice(project):
    """Both objects hold `tortoise`; only the `mcpServers` one may move."""
    path = project / ".mcp.json"
    path.write_text(json.dumps({
        "mcpServers": {"tortoise": {"type": "http", "url": "https://old/mcp",
                                    "headers": {"Authorization": "Bearer tt_x"}}},
        "profiles": {"tortoise": {"enabled": False}},
    }, indent=2) + "\n", encoding="utf-8")

    harness_onboard.write_config("pi", project)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["mcpServers"]["tortoise"]["command"] == "tortoise-mcp-bridge"
    assert written["mcpServers"]["tortoise"]["args"] == []
    assert "headers" not in written["mcpServers"]["tortoise"], (
        "the credential-carrying entry must be replaced, not merged into")
    assert written["profiles"]["tortoise"] == {"enabled": False}


# ── 9 · a TOML harness is REFUSED by name, never written as JSON ─────────
#
# `--harness codex` wrote a JSON document into `~/.codex/config.toml`, which
# Codex cannot parse — so the install did nothing while `wrote:` said the file
# was updated — and, in the other direction, told an existing Codex user their
# valid TOML was "not valid JSON".

def test_codex_is_refused_by_name_and_no_file_is_written(project):
    result = harness_onboard.write_config("codex", project, scope="user")
    target = Path(harness_onboard.Path.home()) / ".codex" / "config.toml"
    assert not result.wrote, "a TOML harness must never be written by this installer"
    assert not target.exists(), "a file appeared at a .toml path that we cannot write"
    joined = "\n".join(result.refusals)
    assert "TOML" in joined, joined
    assert "[mcp_servers.tortoise]" in joined, (
        "the refusal must hand the reader the table to paste — refusing without "
        f"a remedy leaves them stuck: {joined}")


def test_an_existing_codex_config_is_not_called_broken_json(project):
    target = Path(harness_onboard.Path.home()) / ".codex"
    target.mkdir(parents=True)
    config = target / "config.toml"
    config.write_text('[mcp_servers.tortoise]\ncommand = "python3"\n',
                      encoding="utf-8")
    result = harness_onboard.write_config("codex", project, scope="user")
    joined = "\n".join(result.refusals)
    assert "not valid JSON" not in joined, (
        "valid TOML reported as broken JSON sends the user to fix a file that is "
        f"fine: {joined}")
    assert config.read_text(encoding="utf-8").startswith("[mcp_servers.tortoise]"), (
        "the user's own config must be left byte-identical")


# ── 10 · `--uninstall` is VISIBLE ────────────────────────────────────────
#
# The reversal EDITS the user's `AGENTS.md`. Forwarding only `.refusals` printed
# nothing while the file changed, and the CLI returned 0 before any verdict — the
# file's own first AX rule ("its diff is PRINTED") inverted on the arm that has
# no test.

def test_uninstall_prints_the_diff_it_applied(project):
    import io
    harness_onboard.write_instructions("pi", project)
    assert harness_onboard.BEGIN_MARK in (project / "AGENTS.md").read_text()

    result = harness_onboard.onboard("pi", project_dir=project, uninstall=True)
    after = (project / "AGENTS.md").read_text()
    assert harness_onboard.BEGIN_MARK not in after, "the block was not removed"
    assert result.diffs, "the file changed, so the change must be shown"
    buffer = io.StringIO()
    harness_onboard.render(result, out=buffer)
    assert buffer.getvalue().strip(), (
        "`--uninstall` rendered NOTHING while editing the user's AGENTS.md")
    assert harness_onboard.BEGIN_MARK in buffer.getvalue(), (
        "the rendered diff must be the one that was applied")


def test_uninstall_says_so_when_there_is_nothing_to_remove(project):
    (project / "AGENTS.md").write_text("# House rules\n", encoding="utf-8")
    result = harness_onboard.onboard("pi", project_dir=project, uninstall=True)
    assert not result.diffs
    assert result.actions, (
        "a silent exit 0 leaves the user unable to tell 'removed' from "
        "'nothing was there'")
    assert (project / "AGENTS.md").read_text(encoding="utf-8") == "# House rules\n"


def test_a_fenced_example_of_the_block_is_neither_counted_nor_removed():
    """⛔ A FENCED EXAMPLE IS DOCUMENTATION, NOT THE BLOCK.

    A repo that DOCUMENTS what the installer appends puts the markers in a fence.
    The scan was `text.count(...)` and `_strip_block` removed from the first BEGIN
    to the next END, so `--uninstall` emptied the example's fence and exited 0 with
    no refusal — the file's own contract is "removes exactly the marked block
    (never a user's own text)". The sibling installer
    (`install-tortoise-skills.sh`) already skips CommonMark fences for the count AND
    the rewrite, so the two installers must agree here.
    """
    fenced = ("# House rules\n\n```md\n" + harness_onboard.BEGIN_MARK +
              "\nexample body\n" + harness_onboard.END_MARK + "\n```\n\n"
              "My own notes: never delete this.\n")
    assert harness_onboard._markers_well_formed(fenced) == (True, "")
    assert harness_onboard._strip_block(fenced) == fenced, (
        "the fenced example was edited — it is documentation, not our block")


def test_uninstall_on_a_file_that_only_DOCUMENTS_the_block_says_nothing_to_remove(
        project):
    """⛔ THE COUNT SAID "documentation", THE BRANCH BELOW STILL SAID "ours".

    `_marker_pair` reads a marker inside a fence as documentation, but
    `remove_instructions` still branched on `BEGIN_MARK not in before` — a SUBSTRING
    test — so a repo that documents the block in a fenced example took the REMOVAL
    path: `_strip_block` removed nothing, an (empty) diff was recorded, the file was
    written back byte-identical, and `onboard` then printed NOTHING, because the
    "nothing to remove" action is only added when `not removed.diffs`. That is the
    same silent-exit-0 arm `test_uninstall_says_so_when_there_is_nothing_to_remove`
    pins for a file with no markers at all — reached through the one shape the fence
    rule was just added for.
    """
    fenced = ("# House rules\n\n```md\n" + harness_onboard.BEGIN_MARK +
              "\nexample body\n" + harness_onboard.END_MARK + "\n```\n\n"
              "My own notes: never delete this.\n")
    (project / "AGENTS.md").write_text(fenced, encoding="utf-8")
    result = harness_onboard.onboard("pi", project_dir=project, uninstall=True)
    assert not result.diffs, (
        f"nothing was removed, so there is no change to show: {result.diffs!r}")
    assert result.actions, (
        "'nothing to remove' must be SAID — a silent exit 0 is indistinguishable "
        "from a failed removal")
    assert not result.wrote, "a documentation-only file must not be rewritten"
    assert (project / "AGENTS.md").read_text(encoding="utf-8") == fenced, (
        "the documented example is not ours to touch")


def test_a_real_block_is_removed_while_the_fenced_example_survives():
    """Both at once: the real block goes, the example stays, the notes stay."""
    text = ("# House rules\n\n```md\n" + harness_onboard.BEGIN_MARK +
            "\nexample body\n" + harness_onboard.END_MARK + "\n```\n\n"
            + harness_onboard.INSTRUCTIONS + "\n\nMy own notes: keep this.\n")
    assert harness_onboard._markers_well_formed(text) == (True, "")
    stripped = harness_onboard._strip_block(text)
    assert "example body" in stripped, "the fenced example was destroyed"
    assert "My own notes: keep this." in stripped
    assert "Reads go through the Tortoise MCP" not in stripped, (
        "the real block must still be removed")


def test_an_unclosed_fence_is_REFUSED_not_read_as_fenced_to_eof():
    """⛔ "FENCED TO EOF" HID EVERY REAL MARKER BELOW IT — and appended forever.

    My first cut of the fence rule read an unterminated fence as covering the rest
    of the file, so `_marker_pair` saw (0, 0) = "nothing to do" and
    `write_instructions` APPENDED one more copy of the block per run — inside the
    open fence, where `--uninstall` could then never remove it: measured, three runs
    produced three BEGINS and the removal still wrote the file while deleting
    nothing. The sibling installer learned the same lesson (`fenceopen`: *"An
    UNCLOSED fence would hide every real marker below it, and 'no markers' means
    APPEND — one more copy per run"*). Refusing by name costs a clear error instead
    of an unreversible file.
    """
    text = ("# House rules\n\n```md\n" + harness_onboard.BEGIN_MARK +
            "\nhalf-written example\n")
    ok, why = harness_onboard._markers_well_formed(text)
    assert ok is False, "an unclosed fence must be refused, never read as (0, 0)"
    assert "line 3" in why, why

    # ⛔ `_strip_block` ALONE IS NOT SAFE ON THIS SHAPE — it deletes everything
    # after the marker, because `_fence_spans` drops the partial span. Both
    # production callers refuse before reaching it, so the REFUSAL above is the
    # only thing standing between this document and data loss. The earlier
    # `test_a_marker_inside_an_unclosed_fence_is_not_ours` pinned exactly this and
    # was deleted with the doctrine it tested; the fact outlived the doctrine, so
    # it is pinned here rather than dropped.
    assert "half-written example" not in harness_onboard._strip_block(text), (
        "`_strip_block` is destructive on this shape — that is WHY the caller must "
        "refuse first. If this ever starts FAILING, something else began protecting "
        "the user's text, so re-derive whether the refusal is still the only guard "
        "rather than deleting the assertion.")


def test_a_marker_line_preceded_by_a_BOM_is_still_the_marker(tmp_path):
    """⛔ A BYTE-ORDER MARK IS NOT PART OF THE MARKER — and dropping that strip is
    silent and destructive.

    `_is_marker_line` strips `\ufeff` before the anchored compare, matching the
    sibling installer. Without that strip a BOM-prefixed marker is not a marker, and
    WHICH counterexample you get depends on how many lines carry the BOM (measured
    with the strip removed):

    * BOM on the BEGIN line only → `_marker_pair` reads `(0, 1)` and the installer
      REFUSES ("start markers: 0 / end markers: 1 — the marked block is malformed");
    * BOM on BOTH marker lines → `(0, 0)`, so `write_instructions` APPENDS a second
      copy of the block instead of replacing the first — the "one more copy per run"
      failure the unclosed-fence refusal exists to stop.

    Both are pinned below; the second is the one that silently corrupts a file.
    The arm was unpinned (the strip could be deleted with the suite green).
    """
    beg = "\ufeff" + harness_onboard.BEGIN_MARK
    end = "\ufeff" + harness_onboard.END_MARK

    # BOM on the BEGIN line only — still the marker, and the pair is FOUND.
    one = "# House\n\n" + beg + "\nbody\n" + harness_onboard.END_MARK + "\n\nkeep.\n"
    assert harness_onboard._marker_pair(one) == (1, 1), (
        "a marker line carrying a byte-order mark is still the marker — the "
        "compare anchors the whole line after the BOM strip")

    # BOM on BOTH lines — the shape that duplicates the block when the strip is gone.
    both = "# House\n\n" + beg + "\nbody\n" + end + "\n\nkeep.\n"
    assert harness_onboard._marker_pair(both) == (1, 1), (
        "a fully BOM-prefixed block must still read as the block; read as (0, 0) "
        "the installer APPENDS a second copy on every run")
    path = tmp_path / "AGENTS.md"
    path.write_text(both, encoding="utf-8")
    harness_onboard.write_instructions("pi", tmp_path, dry_run=False)
    written = path.read_text(encoding="utf-8")
    assert written.count(harness_onboard.BEGIN_MARK) == 1, (
        "install over a BOM-prefixed block duplicated it: " +
        repr(written.count(harness_onboard.BEGIN_MARK)))


def test_installing_TWICE_never_deletes_a_documented_example(tmp_path):
    """⛔ P0: the APPEND REPAIRED the file's fences, so the second run ate the user's line.

    A file that only DOCUMENTS the block reads `_marker_pair == (0, 0)` — its BEGIN is
    inside a fence, i.e. documentation — so `write_instructions` takes the APPEND branch.
    Appending our own fences RE-PAIRS the file: the same document now reads `(1, 1)`,
    with the USER's documented BEGIN as the block's BEGIN. The next run strips from that
    BEGIN to our END, and the user's own prose between them is GONE — no refusal, exit 0.

    MEASURED at the head before the guard: `refusals=[]`, `BEGINs=1`, sentinel deleted.
    The text below is the minimal shape an exhaustive 4-6 line enumeration produced; it
    needs no exotic separator, just plain backticks and a `+3` indented closer — the
    documentation file this change exists to make work.

    The invariant: an install must never change what a LATER run REMOVES.
    """
    original = ("```\n   ```\n```\n" + harness_onboard.BEGIN_MARK +
                "\nSENTINEL: my own notes, never delete this\n```\n")
    path = tmp_path / "AGENTS.md"
    path.write_text(original, encoding="utf-8")

    first = harness_onboard.write_instructions("pi", tmp_path, dry_run=False)
    assert first.refusals, (
        "writing this block re-pairs the file's fences, so a later run would strip "
        "from the user's own documented BEGIN — the install must refuse instead")
    assert path.read_text(encoding="utf-8") == original, (
        "a refused install must leave the file byte-identical")

    # And the property behind it, stated directly: whatever we write, a later removal
    # must take exactly what we appended and nothing else. A SEPARATE directory, because
    # the writer always targets the harness's own instruction file name.
    plain_dir = tmp_path / "plain-case"
    plain_dir.mkdir()
    plain = plain_dir / "AGENTS.md"
    plain.write_text("# House\n\nTail.\n", encoding="utf-8")
    harness_onboard.write_instructions("pi", plain_dir, dry_run=False)
    harness_onboard.write_instructions("pi", plain_dir, dry_run=False)
    assert plain.read_text(encoding="utf-8").count(harness_onboard.BEGIN_MARK) == 1, (
        "a second install must not duplicate the block on an ordinary file")


def test_a_closer_carrying_an_INFO_STRING_does_not_close_the_fence(tmp_path):
    """⛔ ` ```bash ` IS CONTENT, NOT A CLOSER (CommonMark) — and reading it as one
    DELETED the user's own text.

    The closer branch tested only the run of fence characters, never what followed
    it. So in a document that shows a LANGUAGED fence inside an unlabelled one —
    which is precisely what documentation about fenced blocks writes down — the
    inner ` ```bash ` closed the OUTER fence early, every marker below it read as
    outside the fence, and `--uninstall` removed the marked block *and whatever the
    user had put between it and the end of the file*: measured, a doc carrying
    `user's own line — never delete this` lost that line and reported NO refusal
    (exit 0, file rewritten).

    CommonMark: a closing fence carries no info string, so this document has ONE
    fence, unclosed, and the refusal that already exists for that shape is the
    correct answer — the file must not be touched.
    """
    text = ("# House files\n\n```\necho example\n```bash\n"
            + harness_onboard.BEGIN_MARK +
            "\nuser's own line — never delete this\n" + harness_onboard.END_MARK
            + "\n")
    ok, why = harness_onboard._markers_well_formed(text)
    assert ok is False, (
        "a closer carrying an info string must not close the fence — read as closed, "
        "the markers below it look real and --uninstall deletes the user's text")
    assert "unclosed code fence" in why and "line 3" in why, why

    # The property that matters, end to end: the file is left BYTE-IDENTICAL.
    tmp = tmp_path / "AGENTS.md"
    tmp.write_text(text, encoding="utf-8")
    result = harness_onboard.remove_instructions("pi", tmp.parent, dry_run=False)
    assert result.refusals, "a malformed pair must refuse rather than remove"
    assert tmp.read_text(encoding="utf-8") == text, (
        "the user's own line was destroyed: " + repr(tmp.read_text(encoding="utf-8")))


def test_a_four_space_indented_example_is_not_ours_either():
    """A fence inside a LIST ITEM is indented — CommonMark agrees, so must we.

    `indent <= 3` excluded it, so a 4-space-indented documentation example read as
    the real block: measured, `--uninstall` deleted the example's body and exited 0
    with no refusal. `MarkdownIt("commonmark")` parses the same input as a fence
    whose content is the example, and the sibling installer refuses this shape for
    exactly that reason.
    """
    text = ("1. Document the block:\n\n    ```md\n    " + harness_onboard.BEGIN_MARK +
            "\n    example body\n    " + harness_onboard.END_MARK +
            "\n    ```\n\nMy own notes: keep.\n")
    assert harness_onboard._markers_well_formed(text) == (True, "")

    # ⛔ AND A CLOSER MAY NOT BE INDENTED MORE THAN ITS OPENER. The same relaxation
    # applied to the closer makes a fence nested INSIDE an outer one close the outer
    # one early — then the markers SHOWN IN THE EXAMPLE read as the real block and
    # `--uninstall` deletes the example's body. Measured: exit 0, no refusal, and the
    # body gone. None of the four fence arms closed at a deeper indent than their
    # opener, which is why this stayed green.
    nested = ("# House rules\n\n```md\nWrite the block inside a list item:\n"
              "    ```\n    " + harness_onboard.BEGIN_MARK +
              "\n    our sentences — never delete this example body\n    " +
              harness_onboard.END_MARK + "\n    ```\n```\n"
              "\nMy own later notes: never delete this.\n")
    assert "never delete this example body" in harness_onboard._strip_block(nested), (
        "a closer indented deeper than its opener closed the OUTER fence early, so the "
        "markers inside the example were read as the real block and the example body "
        "was deleted")
    assert "example body" in harness_onboard._strip_block(text), (
        "a 4-space-indented example was deleted")


def test_a_LEGAL_closer_indent_is_still_a_closed_fence():
    """⛔ STRICT-BUT-WRONG: the nested-fence rule refused a CommonMark-Legal file.

    The previous fix made a closer illegal once it out-indented its opener, which is
    what stops a fence nested inside an outer one from closing the OUTER one early.
    Applied alone it also refused the shape CommonMark explicitly allows — *"the
    closing fence may be indented up to three spaces"* — and then the scan ended
    OPEN, so BOTH writers hard-refused the file:

        onboard   --  `an unclosed code fence opened on line 5` … `The two sentences
                      were NOT written`
        --uninstall --  `an unclosed code fence opened on line 21` … `REFUSING to
                      remove`

    on a file whose only fault was a legal `+2` closer, with a remedy that named the
    wrong object (it told the reader to finish a partial marker pair). Fail-closed,
    so no text was lost, but the reversibility promise broke for that file — which is
    why the lenient reading is now a FALLBACK rather than the rule: it is used only
    when the strict one produces an impossible diagnosis.

    ⛔ The allowance is in COLUMNS, not characters. `len(line) - len(lstrip)` counts a
    tab as ONE, so a tab-indented opener (1 char, 4 columns) against a 4-space closer
    (4 chars, 4 columns) read as "deeper" and was refused too.
    """
    for pad in (0, 1, 2, 3):
        text = "# House rules\n\n```md\nexample\n" + " " * pad + "```\n"
        spans, unclosed = harness_onboard._fence_scan(text)
        assert unclosed is None, (
            f"a closer indented +{pad} beyond its opener is LEGAL (up to +3) and must "
            f"close the fence; it was refused as unclosed on line {unclosed}")
        assert spans, f"+{pad}: a closed fence produced no span"
        assert harness_onboard._markers_well_formed(text) == (True, ""), (
            f"+{pad}: a file with no markers must be well-formed, not refused: "
            + repr(harness_onboard._markers_well_formed(text)))

    # The tab arm: 1 character, 4 columns — the same visual indent as 4 spaces.
    tabbed = "# House rules\n\n\t```md\nexample\n    ```\n"
    _spans, unclosed = harness_onboard._fence_scan(tabbed)
    assert unclosed is None, (
        "a tab-indented opener (1 char = 4 columns) compared against a 4-space "
        "closer (4 chars = 4 columns) is the SAME indent, not a deeper one; the "
        "comparison must be in columns")

    # ⛔ AND THE COLUMNS ARM MUST BE ABLE TO FAIL. The two shapes above do NOT
    # discriminate it: counting a tab as ONE still reads that closer as deeper in
    # strict and still lets the lenient pass close it (`4 <= 1 + 3`), so reverting
    # `_indent_columns` to `len(line) - len(line.lstrip())` left the WHOLE FILE GREEN
    # (measured: `104 passed`). That is the same "a guard that cannot fail is not
    # coverage" shape the END-half finding names, on the third arm of this fix.
    #
    # This shape separates the two readings: a tab opener is 4 COLUMNS but 1
    # CHARACTER, so a 6-space closer is `+2` (legal) in columns and `+5` (illegal) in
    # characters — legal in columns it must close, in characters both passes leave it
    # open and the file is refused.
    assert harness_onboard._indent_columns("\t```") == 4, (
        "the tab stop is 4 COLUMNS (CommonMark's own), not 1 character")
    assert harness_onboard._indent_columns("\t\tx") == 8, (
        "a second tab advances to the NEXT 4-column stop, not to 5")
    tab_to_six_spaces = "# House rules\n\n\t```md\nexample\n      ```\n"
    _spans, unclosed = harness_onboard._fence_scan(tab_to_six_spaces)
    assert unclosed is None, (
        "a tab opener is 4 COLUMNS, so a 6-space closer is only +2 beyond it and "
        "LEGAL; counted in characters the opener looks like 1 and this closer like "
        "+5, which refused a file CommonMark closes — it was refused as unclosed on "
        f"line {unclosed}")
    assert harness_onboard._markers_well_formed(tab_to_six_spaces) == (True, ""), (
        "a tab-opener/six-space-closer file carries no markers and must be "
        "well-formed, not refused: "
        + repr(harness_onboard._markers_well_formed(tab_to_six_spaces)))

    # ⛔ THE STRICT READING MUST BE PREFERRED — AND THIS IS WHERE THAT CAN FAIL.
    # The arm below originally pinned a `+4` nested example, which discriminates
    # NOTHING: `_fence_scan_pass` never reads a `+4` fence as a closer under EITHER
    # allowance, so deleting the strict-first preference entirely (pure LENIENT)
    # left the WHOLE FILE GREEN (measured: `104 passed`). The preference is the
    # entire point of the two-pass fix, so a guard that cannot fail on it is the
    # same defect class as the END-half finding.
    #
    # The shapes that DO discriminate are the ones where the two readings disagree —
    # a nested example indented `+1..+3`, where CommonMark says the inner fence closes
    # the OUTER one and strict says it does not. Erring toward "this is
    # documentation" is the deliberate direction (`_fence_scan`: *"erring toward
    # 'this is documentation, leave it' is the only direction that cannot destroy
    # text"*), and it is what stops `--uninstall` from reading the example's markers
    # as the real block. Measured under pure LENIENT, every one of `+1..+3` DELETES
    # the example body (`body_kept=False`); under the strict-first scan it survives.
    for shallow in (1, 2, 3, 4):
        pad = " " * shallow
        nested = ("# House rules\n\n```md\nWrite the block inside a list item:\n"
                  + pad + "```\n" + pad + harness_onboard.BEGIN_MARK + "\n"
                  + pad + "never delete this example body\n"
                  + pad + harness_onboard.END_MARK + "\n"
                  + pad + "```\n```\n\nMy own later notes: never delete this.\n")
        stripped = harness_onboard._strip_block(nested)
        assert "never delete this example body" in stripped, (
            f"a +{shallow} nested example's body was deleted: the lenient reading "
            "closed the OUTER fence on the inner closer, so the markers shown in the "
            "example read as the real block — the strict pass must be tried FIRST "
            "and kept whenever it closes the file")
        assert "My own later notes: never delete this." in stripped, (
            f"+{shallow}: the user's own line outside the example was deleted")

    # ⛔ AND THE LENIENT PASS IS STILL ALLOWED TO CLOSE A FILE THE STRICT ONE CANNOT
    # — that is finding 1's fix, and this asserts the two rules coexist: the strict
    # preference must not have been bought back by refusing legal files again.
    legal = "# House rules\n\n```md\nexample\n  ```\n"
    _spans, strict_unclosed = harness_onboard._fence_scan_pass(legal, allowance=0)
    assert strict_unclosed is not None, (
        "fixture check: this file's closer is deeper than its opener, so the STRICT "
        "reading is expected to leave it open")
    assert harness_onboard._fence_scan(legal)[1] is None, (
        "the lenient fallback must still close a file whose only closer is a legal "
        "+2, or finding 1's regression is back")


def test_an_unclosed_fence_is_still_refused_when_BOTH_readings_leave_it_open():
    """The fallback must not become a way to accept a genuinely unclosed fence."""
    for text in ("# House\n\n```md\nno closer at all\n",
                 "# House\n\n```md\n    ```\nstill inside\n"):
        _spans, unclosed = harness_onboard._fence_scan(text)
        assert unclosed is not None, (
            "neither reading closes this fence, so it MUST be refused: " + repr(text))
        ok, why = harness_onboard._markers_well_formed(text)
        assert ok is False and "unclosed code fence" in why, why


def test_a_fenced_example_carrying_a_line_separator_cannot_shift_the_removal():
    """⛔ TWO LINE DECOMPOSITIONS, ONE INDEX — the user's own text paid for it.

    `_strip_block` walked `text`'s lines and compared each against the SAME INDEX
    of `_outside_fences(text).splitlines()`. Blanking keeps only `\n`, but
    `str.splitlines()` ALSO breaks on `\u2028` (and `\v`, `\f`, `\x85`, …), so one
    such character INSIDE the fenced example drops a line from the blanked view and
    shifts every later index by one — the marker test then fires on the WRONG line.

    Measured on the pre-fix code, this exact shape (docs fence on top, the
    installer-appended block at the bottom) lost `My own notes: never delete this.`,
    KEPT the block's body, and left the block's END behind — the file's contract is
    "removes exactly the marked block (never a user's own text)", and the leftover
    END makes every later run REFUSE. The character is invisible in most editors,
    so nothing warns the user.
    """
    text = ("# House rules\n\n```md\n" + harness_onboard.BEGIN_MARK +
            "\nexample\u2028body\n" + harness_onboard.END_MARK + "\n```\n\n"
            "My own notes: never delete this.\n"
            + harness_onboard.INSTRUCTIONS)
    assert harness_onboard._markers_well_formed(text) == (True, ""), (
        "the fixture must be a WELL-FORMED file — that is the state `--uninstall` "
        "is reached in")
    assert harness_onboard._marker_pair(text) == (1, 1), (
        "one real block; the fenced copy is documentation")
    stripped = harness_onboard._strip_block(text)
    assert "My own notes: never delete this." in stripped, (
        "the user's own line was destroyed by an index shift: " + repr(stripped))
    assert "Reads go through the Tortoise MCP" not in stripped, (
        "the real block's body must still be removed")
    assert stripped.count(harness_onboard.END_MARK) == 1, (
        "the block's END must go with it — a leftover one makes every later run "
        "REFUSE: " + repr(stripped))
    assert stripped.count(harness_onboard.BEGIN_MARK) == 1, (
        "only the fenced example's BEGIN may remain: " + repr(stripped))


def test_a_prose_mention_of_a_marker_is_not_the_block():
    """The marker must be ALONE on its line — a substring match ate the prose.

    Measured before the fix: `"Our installer writes <BEGIN>" … "and <END> at the
    end."` lost BOTH lines, and `"<BEGIN><END>"` on one line swallowed everything
    after it. The sibling installer matches the anchored form; so does this now.
    """
    prose = ("# House\n\nOur installer writes " + harness_onboard.BEGIN_MARK +
             "\nat the top, and " + harness_onboard.END_MARK + " at the end.\n\nkeep.\n")
    assert harness_onboard._markers_well_formed(prose) == (True, "")
    stripped = harness_onboard._strip_block(prose)
    assert harness_onboard.BEGIN_MARK in stripped, "a prose mention was removed"
    # ⛔ BOTH HALVES, because pinning only the BEGIN half left the END half revertible
    # to a substring with the WHOLE SUITE GREEN. Measured on the previous revision:
    # `elif not fenced and END_MARK in line:` — the fence gate kept, so only the prose
    # half reverted — DELETED `and <END> at the end.` and every test still passed
    # (`102 passed`), because this arm asserted the BEGIN prose line and `keep.` and
    # nothing about the END prose line. The behaviour was already correct; only the
    # assertion was missing, which is the shape of a guard that cannot fail.
    assert "at the end." in stripped, (
        "a prose END mention was removed: the END arm must be anchored to the marker "
        "ALONE on its line, exactly like the BEGIN arm — " + repr(stripped))
    assert stripped.count(harness_onboard.END_MARK) == 1, (
        "the prose END mention must survive byte-identically: " + repr(stripped))
    assert stripped.count(harness_onboard.BEGIN_MARK) == 1, (
        "the prose BEGIN mention must survive byte-identically: " + repr(stripped))
    assert "keep." in stripped

    shared = ("# House\n\n" + harness_onboard.BEGIN_MARK +
              harness_onboard.END_MARK + "\n\nkeep.\n")
    assert "keep." in harness_onboard._strip_block(shared), (
        "a line carrying both markers swallowed everything after it")


# ── 11 · `credentials_present` reads `./.tortoise` ───────────────────────
#
# `rel.lstrip("./")` strips a CHARACTER SET, not a prefix, so the first store
# became `tortoise` — a self-hoster keeping the key in the project-scope store
# (the first source this module's own docstring names) was told `no-credential`
# with the key sitting in the file it was supposed to read.

def test_the_project_scope_store_is_read_at_the_project_path(project, monkeypatch):
    monkeypatch.chdir(project)
    (project / ".tortoise").write_text(
        json.dumps({"api_key": "tt_project_store_14607"}), encoding="utf-8")
    found = mcp_selfcheck.credentials_present()
    assert any(entry.startswith("file:") and entry.endswith(".tortoise")
               for entry in found), (
        "the project-scope store was not read — it looks for <cwd>/tortoise "
        f"instead of <cwd>/.tortoise; found {found!r}")


# ── 12 · `_missing_module` checks the module the entry RUNS ──────────────
#
# `import {module.split('.')[0]}` passed on an interpreter whose `tortoise`
# predates `mcp_bridge` — the plausible trigger, since the entry was made
# portable precisely because an installed copy can be old.

def test_missing_module_checks_the_dotted_module_not_its_package(
        tmp_path, monkeypatch):
    import sys

    package = tmp_path / "pkgs14607" / "pkg14607"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "pkgs14607"))

    assert mcp_selfcheck._missing_module(sys.executable, "pkg14607") == "", (
        "the package itself imports, so this row must be clean")
    reason = mcp_selfcheck._missing_module(sys.executable, "pkg14607.sub14607")
    assert reason, (
        "a package that imports while its SUBMODULE does not was reported as "
        "spawnable — the check must import the dotted name the entry runs")


# ── 13 · the CLI lets `default_url()` supply the endpoint ────────────────

def test_the_cli_does_not_hardcode_the_hosted_default(project, monkeypatch, tmp_path):
    """`TORTOISE_MCP_URL` must win at WRITE time on the path users run.

    `url=getattr(args,"url",None) or DEFAULT_MCP_URL` meant `onboard` never saw
    `None`, so `default_url()` was dead on the CLI and a self-hosting box still got
    the hosted default written into its entry — the write-time disagreement the
    helper was added to close, passing at the library level only.
    """
    from types import SimpleNamespace

    from tortoise import __main__ as cli

    self_hosted = "http://self-hosted-14607.invalid/mcp"
    monkeypatch.setenv("TORTOISE_MCP_URL", self_hosted)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x")
    # ⛔ `dir=` is a knob the CODE under test resolves, so this arm's sandbox was
    # only as good as that resolution. Measured while fixing #14607: with
    # `project_dir=_Path.cwd()` in `_cmd_onboard_harness`, this test wrote its
    # `.invalid` endpoint into the REPO'S OWN `.mcp.json` and then reported the
    # FileNotFoundError below — a repo-mutating test whose symptom named the
    # fixture, not the damage, and whose only real signal was a downstream
    # `TestCommittedRepoMcpJson` arm going red over a committed config.
    # ⛔ chdir to an EMPTY scratch dir, NOT to `project`: the write must still land
    # in `project` only because `dir` was honoured, so a `dir` regression reds here
    # (the fixture file is absent) instead of passing on a cwd coincidence — and
    # the damage can only land in scratch, never in the checkout.
    scratch = tmp_path / "not-the-checkout"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    args = SimpleNamespace(
        harness="pi", dir=str(project), url=None, dry_run=False, verify=False,
        no_verify=True, no_hooks=True, no_instructions=True, uninstall=False,
        scope="project")
    cli._cmd_onboard_harness(args)
    entry = json.loads((project / ".mcp.json").read_text(
        encoding="utf-8"))["mcpServers"]["tortoise"]
    assert entry["env"]["TORTOISE_MCP_URL"] == self_hosted, (
        "the operator's own endpoint must win at WRITE time — otherwise the entry "
        "and the verification disagree by construction")


# ── 14 · a WITHHELD credential is a credential class, not a server error ──

def test_a_withheld_credential_is_not_classified_as_a_server_error():
    """Co-source conflict: the key belongs to another host, so it was WITHHELD.

    The request carried NO credential, which is why `server-error` ("the endpoint
    answered with an error that is neither transport nor auth") is the one class
    that cannot be right. The detail names both hosts, and the FIX must tell the
    reader to point the ENTRY somewhere else — not to re-mint a working key.
    """
    from tortoise import mcp_client

    exc = mcp_client.MCPCredentialHostMismatchError(
        "MCP-CREDENTIAL-HOST-MISMATCH: the credential supplied by TORTOISE_API_KEY "
        "belongs to http://store-host-14607/mcp, while this client talks to "
        "http://entry-host-14607/mcp. Nothing was sent.")
    status = mcp_selfcheck._classify_probe_failure(exc)
    assert status == mcp_selfcheck.NO_CREDENTIAL, (
        f"a withheld credential was classified {status!r} — it is a credential "
        "class: the request was sent with no credential at all")
    fix = mcp_selfcheck._fix_for(exc, status)
    assert "WITHHELD" in fix and "entry" in fix.lower(), (
        "the remedy must point at the entry, not at the key — the key is fine, "
        f"only its host disagrees: {fix!r}")
    assert "re-mint" not in fix.lower(), (
        f"re-minting a valid key does not fix a host mismatch: {fix!r}")


def test_an_unset_cwd_variable_is_not_described_as_an_empty_bearer(project, monkeypatch):
    """The empty-bearer story belongs to a HEADER, so it is emitted only for one.

    A stdio entry whose unset variable is its WORKING DIRECTORY has no
    `Authorization` header at all: telling the reader its request "would carry
    `Authorization: Bearer ` (empty)" and earn `-32001` names a layer that entry
    never uses — the wrong-layer claim this module exists to remove. The class
    (`env-unset`) and the fix are unchanged; only the mechanism sentence must not
    be invented.
    """
    for name in mcp_selfcheck.CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcp_selfcheck, "CREDENTIAL_FILES", ())
    monkeypatch.delenv("WORKDIR_14607", raising=False)
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "cwd": "${WORKDIR_14607}",
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET, verdict.line()
    assert "WORKDIR_14607" in verdict.line(), verdict.line()
    assert "Bearer" not in verdict.line(), (
        "this entry has no Authorization header, so a sentence about an empty "
        "bearer names a layer it never uses: " + verdict.line())


def test_a_literal_bearer_with_an_unset_other_header_is_not_an_empty_bearer(
        project, monkeypatch):
    """The guard is the INTERSECTION: an `Authorization` leaf AND this unset name.

    Two earlier revisions of it were wrong in opposite directions: it fired for a
    stdio entry whose unset variable was a `cwd`, then for an entry whose
    `Authorization` value is a LITERAL bearer while the unset name belonged to a
    different header. Here the bearer in the file is non-empty and the unset name
    is somebody else's — so a sentence about `Authorization: Bearer ` (empty) is a
    claim about a header this entry does not have.
    """
    monkeypatch.delenv("RV14607_UNSET", raising=False)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_present-14607")
    _write_config(project, {
        "type": "http",
        "url": "https://api.premiselabs.co/mcp/",
        "headers": {"Authorization": "Bearer tt_literal_in_file",
                    "X-Org-Id": "${RV14607_UNSET}"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET, verdict.line()
    assert "RV14607_UNSET" in verdict.line()
    assert "Bearer ` (empty)" not in verdict.line(), (
        "the bearer in this file is a literal; the unset name is a different "
        "header, so the empty-bearer sentence is a wrong-layer claim: " + verdict.line())


def test_a_missing_credential_still_carries_a_remedy():
    """Every DOWN line owes the reader a fix — including the credential classes.

    `no-credential` arrived on the PROBE path (`MCPKeyEmptyError`, or the
    `MCP-KEY-EMPTY` marker) and had no `_FIX_BY_CLASS` entry, so a probe that
    resolved nothing rendered `DOWN [no-credential]: …` with an EMPTY remedy —
    the dead end the module's own docstring says it exists to remove. The class
    names the layer; the fix has to say what to do about it.
    """
    class _KCEmpty(Exception):
        pass

    status = mcp_selfcheck._classify_probe_failure(_KCEmpty(
        "MCP-KEY-EMPTY: no credential resolved from TORTOISE_API_KEY, ./.tortoise, "
        "~/.tortoise/credentials.json"))
    assert status == mcp_selfcheck.NO_CREDENTIAL, status
    fix = mcp_selfcheck._fix_for(_KCEmpty("MCP-KEY-EMPTY"), status)
    assert fix.strip(), (
        "a no-credential verdict rendered no remedy at all — the DOWN line ends "
        "at the class name and the reader has nowhere to go")
    assert "key" in fix.lower(), f"the remedy must be about the key: {fix!r}"


def test_a_5xx_answer_is_a_server_error_not_a_transport_failure():
    """A host that ANSWERS has not become unreachable — the mirror of the
    auth-vs-transport collapse this module exists to prevent.

    The transport token list carried a bare `"unavailable"`, which matched
    httpx's `Client error '503 Service Unavailable'` and classified an ANSWERING
    host as `endpoint-unreachable` — whose fix sends the operator to check
    egress/DNS for a machine that just replied. `server-error` is the class the
    module's own table assigns to a 5xx; a genuine transport phrase must still
    reach `endpoint-unreachable`.
    """
    class _Http(Exception):
        pass

    for text in ("Client error '503 Service Unavailable' for url 'http://h/mcp'",
                 "Client error '502 Bad Gateway' for url 'http://h/mcp'",
                 "500 Internal Server Error"):
        status = mcp_selfcheck._classify_probe_failure(_Http(text))
        assert status == mcp_selfcheck.SERVER_ERROR, (
            f"{text!r} was classified {status!r} — the host answered, so this is "
            "not a transport failure")
    for text in ("All connection attempts failed",
                 "[Errno -3] Temporary failure in name resolution"):
        status = mcp_selfcheck._classify_probe_failure(_Http(text))
        assert status == mcp_selfcheck.UNREACHABLE, (
            f"{text!r} was classified {status!r} — a real transport failure must "
            "still say so")


# ── the entry is resolved the way the harness resolves it (walk UP) ───────

def test_a_cwd_below_the_repo_root_still_finds_the_repo_entry(tmp_path):
    """`pi`'s mcp-client walks UP to the git top-level; reading only the cwd lies.

    Measured before this fix: from `<worktree>/tortoise`, `mcp-status` named
    `~/.pi/agent/.mcp.json` (http) while the harness loads the worktree root's
    `.mcp.json` (stdio bridge, which WINS) — the wrong file, the wrong transport
    and the wrong class.
    """
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    nested = root / "tortoise" / "deep"
    nested.mkdir(parents=True)
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:9999/mcp"}}}}),
        encoding="utf-8")
    source, entry, _read, status = mcp_selfcheck.read_entry("pi", project_dir=nested)
    assert status == mcp_selfcheck.OK, source
    assert source == str(root / ".mcp.json"), source
    assert entry["type"] == "stdio"


def test_the_walk_stops_at_the_git_top_level(tmp_path):
    """A `.mcp.json` ABOVE the repo must not be adopted."""
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "http", "url": "https://wrong-14607.invalid/mcp"}}}),
        encoding="utf-8")
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    source, entry, _read, status = mcp_selfcheck.read_entry("pi", project_dir=root)
    assert entry is None, f"adopted an entry above the git top-level: {source}"
    assert status == mcp_selfcheck.ENTRY_ABSENT


# ── the project credential store is scoped to project_dir ────────────────

def test_the_project_credential_store_is_read_from_project_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".tortoise").write_text(
        json.dumps({"api_key": "tt_project_store_key"}), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert any(".tortoise" in s
               for s in mcp_selfcheck.credentials_present(project)), (
        "the project's own credential store was not read when the cwd differed — a "
        "false `no-credential` whose remedy is a key that is already on disk")


# ── a MALFORMED marker pair must be refused, never "repaired" by deleting ──

def test_a_dangling_begin_marker_is_refused_instead_of_eating_user_text(
        project, monkeypatch):
    """Measured before the fix: install appended a second block, uninstall then
    deleted from the FIRST BEGIN to the first END — i.e. the user's own text."""
    monkeypatch.setenv("TORTOISE_MCP_URL", "http://127.0.0.1:9999/mcp")
    path = project / "AGENTS.md"
    user_text = "My own later notes: never delete this."
    path.write_text(
        f"# House rules\n\n{harness_onboard.BEGIN_MARK}\n\n{user_text}\n",
        encoding="utf-8")

    install = harness_onboard.write_instructions("pi", project)
    assert install.refusals, "a dangling BEGIN must REFUSE, not append a second block"
    assert path.read_text().count(harness_onboard.BEGIN_MARK) == 1
    assert user_text in path.read_text()

    removal = harness_onboard.remove_instructions("pi", project)
    assert removal.refusals, "uninstall must refuse a malformed pair"
    assert user_text in path.read_text(), "the reversal deleted the user's own text"


def test_a_well_formed_block_still_round_trips(project, monkeypatch):
    """The guard must not block the safe path it protects."""
    monkeypatch.setenv("TORTOISE_MCP_URL", "http://127.0.0.1:9999/mcp")
    path = project / "AGENTS.md"
    path.write_text("# House\n\nuser notes\n", encoding="utf-8")
    assert not harness_onboard.write_instructions("pi", project).refusals
    assert harness_onboard.BEGIN_MARK in path.read_text()
    assert not harness_onboard.remove_instructions("pi", project).refusals
    assert harness_onboard.BEGIN_MARK not in path.read_text()
    assert "user notes" in path.read_text()


# ── layers are MERGED per field, the way the harness merges them ──────────

def test_a_repo_delta_that_sets_only_one_field_is_not_a_missing_command(
        tmp_path, monkeypatch):
    """`pi`'s own recovery hint is "set only `timeoutMs` in `.mcp.json`"."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "stdio", "command": sys.executable,
                     "args": ["-m", "tortoise.mcp_bridge"],
                     "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:9999/mcp"}}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"timeoutMs": 40000}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status != mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.transport == "stdio"
    assert len(verdict.configs_read) == 2, (
        "every layer consulted must be named, not only the one the walk stopped at")


# ── a URL's digits are not a status code ─────────────────────────────────

def test_a_url_containing_401_does_not_become_an_auth_verdict():
    class Fake(Exception):
        pass

    same_answer = "Client error '500 Internal Server Error' for url '{}'"
    for url in ("http://127.0.0.1:9/401/mcp", "http://127.0.0.1:9/plain/mcp"):
        status = mcp_selfcheck._classify_probe_failure(Fake(same_answer.format(url)))
        assert status == mcp_selfcheck.SERVER_ERROR, (url, status)
    # …while a REAL refusal and a REAL transport failure still classify.
    assert mcp_selfcheck._classify_probe_failure(
        Fake("401 Unauthorized from http://h/mcp")) == mcp_selfcheck.AUTH_REJECTED
    assert mcp_selfcheck._classify_probe_failure(
        Fake("All connection attempts failed to http://h/mcp")) == mcp_selfcheck.UNREACHABLE


# ── the installer writes where the verifier reads ────────────────────────

def test_the_project_config_is_written_at_the_repo_root_not_a_nested_shadow(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    nested = root / "tortoise"
    nested.mkdir()
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"x": 1}}}),
                                    encoding="utf-8")
    result = harness_onboard.write_config("pi", nested)
    assert result.wrote == [str(root / ".mcp.json")], result.wrote
    assert not (nested / ".mcp.json").exists(), (
        "a nested .mcp.json SHADOWS the repo-root config for every session started "
        "below it, hiding that file's other servers")
    servers = json.loads((root / ".mcp.json").read_text())["mcpServers"]
    assert "tortoise" in servers and "other" in servers


# ── `claude-code` is an alias, not a harness without a seam ──────────────

def test_the_claude_code_alias_finds_the_claude_seam(project, monkeypatch):
    monkeypatch.setenv("TORTOISE_MCP_URL", "http://127.0.0.1:9999/mcp")
    result = harness_onboard.onboard("claude-code", project_dir=project,
                                     hooks=True, instructions=False, live=False,
                                     dry_run=True)
    assert not [r for r in result.refusals if "seam" in r], (
        "a seam that IS the right artifact must not be refused by alias")


# ── the merge must DELETE the other transport's fields, not inherit them ──

def test_a_repo_entry_declaring_stdio_does_not_inherit_the_base_http_headers(
        tmp_path, monkeypatch):
    """The harness deletes `url`/`headers`/`oauth` when a layer declares `command`.

    Measured before this arm: the shipped bridge in the repo layer on top of an
    http hub base reported `env-unset` about a `${VAR}` in a header the CHILD NEVER
    RECEIVES — a false DOWN naming the good file as `source` and prescribing the
    install the user already has.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "http", "url": "https://api.premiselabs.co/mcp/",
                     "headers": {"Authorization": "Bearer ${TORTOISE_MCP_API_KEY}"}}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}}}}),
        encoding="utf-8")

    _source, entry, _read, _status = mcp_selfcheck.read_entry("pi", project_dir=repo)
    assert "headers" not in entry and "url" not in entry, entry
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.transport == "stdio", verdict.line()
    assert verdict.status != mcp_selfcheck.ENV_UNSET, verdict.line()


def test_a_stdio_entry_over_an_http_base_is_still_checked_for_its_command(
        tmp_path, monkeypatch):
    """No inherited `url` may beat an explicit `type: stdio`."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "http", "url": "https://api.premiselabs.co/mcp/"}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "/nonexistent/14607/python3",
        "args": ["-m", "tortoise.mcp_bridge"]}}}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()


def test_a_wrapper_command_is_not_import_probed():
    """`uv run python -m …` is a wrapper; probing it graded the wrong program."""
    assert not mcp_selfcheck._looks_like_python("uv")
    assert not mcp_selfcheck._looks_like_python("/usr/local/bin/npx")
    assert mcp_selfcheck._looks_like_python("python3")
    assert mcp_selfcheck._looks_like_python("/opt/venv/bin/python3.12")


def test_the_instruction_block_lands_at_the_repo_root(tmp_path):
    """Split from the config, the install wrote a nested AGENTS.md nobody reads."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    nested = root / "tortoise"
    nested.mkdir()
    (root / "AGENTS.md").write_text("# root\n\nuser text\n", encoding="utf-8")
    result = harness_onboard.write_instructions("pi", nested)
    assert result.wrote == [str(root / "AGENTS.md")], result.wrote
    assert not (nested / "AGENTS.md").exists()
    assert harness_onboard.BEGIN_MARK in (root / "AGENTS.md").read_text()


# ── `type` is not a transport selector: no url and no command cannot load ─

def test_an_entry_with_neither_url_nor_command_is_never_ok(project, monkeypatch):
    """Measured before this arm: `{"type": "http", "headers": {...}}` probed the
    CLIENT-resolved endpoint and returned `OK — live call succeeded`, exit 0, for a
    config the harness cannot load (`has neither 'command' nor 'url'`)."""
    _write_config(project, {"type": "http",
                            "headers": {"Authorization": "Bearer tt_whatever"}})
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_whatever")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    # ⛔ `type` IS NOT BLAMED (#14617 F2). The old sentence ended "its `type` does
    # not select a transport", which is false — `type` is not a selector in the
    # harness at all, it dispatches on `url`/`command` — and it sent the reader to
    # inspect a field that was never the problem.
    assert "`url`" in verdict.detail and "`command`" in verdict.detail
    assert "its `type` does not" not in verdict.detail, verdict.detail
    assert not verdict.ok and verdict.exit_code != 0


# ── the two merge shapes the harness documents ──────────────────────────

def _layers(tmp_path, monkeypatch, *, base, repo_entry):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": base}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": repo_entry}}), encoding="utf-8")
    return repo


def test_an_ambiguous_BASE_still_loads_behind_a_field_delta(tmp_path, monkeypatch):
    """A base declaring BOTH transports is copied verbatim; only a DELTA is ignored."""
    repo = _layers(tmp_path, monkeypatch,
                   base={"type": "http", "url": "https://api.premiselabs.co/mcp/",
                         "command": "python3"},
                   repo_entry={"timeoutMs": 40000})
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status != mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.status != mcp_selfcheck.ENTRY_ABSENT, verdict.line()


def test_a_falsy_transport_is_ABSENCE_not_a_delta_value(tmp_path, monkeypatch):
    """`{"command": ""}` must not erase the base's working transport."""
    repo = _layers(tmp_path, monkeypatch,
                   base={"type": "stdio", "command": "python3",
                         "args": ["-m", "tortoise.mcp_bridge"],
                         "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:9999/mcp"}},
                   repo_entry={"command": ""})
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.transport == "stdio", verdict.line()
    assert verdict.status != mcp_selfcheck.COMMAND_MISSING, verdict.line()


def test_a_repo_only_entry_declaring_both_transports_is_kept_over_url(
        tmp_path, monkeypatch):
    """Dropping it would zero a working server; the harness keeps and runs over `url`."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)          # no base entry at all
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "http", "url": "https://api.premiselabs.co/mcp/",
        # ⛔ the credential layer is NOT what this arm grades: since #14617 F6 an
        # http entry with no `Authorization` header is `no-credential` (a config
        # sends only what it declares), so a literal header keeps the TRANSPORT
        # question — the one this arm exists for — the thing under test.
        "headers": {"Authorization": "Bearer tt_literal_14607"},
        "command": "python3"}}}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.transport == "http"


def test_the_default_relative_dir_still_writes_the_repo_root_config(tmp_path, monkeypatch):
    """The CLI's `--dir` default is `Path(".")`; `Path(".").parents == []`."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    sub = root / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    result = harness_onboard.write_config("pi", Path("."))
    assert result.wrote == [str(root / ".mcp.json")], result.wrote
    assert not (sub / ".mcp.json").exists()


def test_a_non_string_transport_is_unloadable_not_a_live_transport(project, monkeypatch):
    """The harness DROPS an entry whose `url`/`command` is a truthy non-string.

    Treating it as live re-opened the false PASS this PR closes: `declared_endpoint`
    returns None for a non-string, so the probe graded the CLIENT-resolved endpoint
    and printed `OK` for a config the harness had dropped. A non-string `command`
    also raised out of `classify`, so `mcp-status` tracebacked.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    for entry in ({"url": ["https://api.premiselabs.co/mcp/"]},
                  {"url": {"host": "x"}},
                  {"url": 123},
                  {"command": ["python3"]},
                  {"command": 7}):
        _write_config(project, entry)
        verdict = mcp_selfcheck.classify("pi", project_dir=project)   # must not raise
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, (entry, verdict.line())
        assert not verdict.ok and verdict.exit_code != 0


# ── JS truthiness: `[]` and `{}` are TRUTHY, so the harness drops the entry ──

def test_empty_container_transports_are_unloadable_like_the_harness_says(
        project, monkeypatch):
    """`!![]` and `!!{}` are TRUE in JS — Python reads both as falsy.

    The harness predicate is `typeof … !== "string" && !!…`, so those entries are
    DROPPED; a Python-truthy guard read them as absent and kept an entry the harness
    had thrown away, which is the false PASS this whole guard exists to close.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    # ⛔ A container transport ALONE cannot discriminate: the old guard popped it as
    # falsy and landed on the same class. The false PASS was reachable through a
    # container transport BESIDE a working one, which the old code read as "absent"
    # and kept — so those are the entries that red on a revert.
    for entry in ({"url": []}, {"url": {}}, {"command": []}, {"command": {}},
                  {"url": [], "command": "python3"},
                  {"command": [], "url": "https://api.premiselabs.co/mcp/"},
                  {"url": {}, "command": "python3"}):
        _write_config(project, entry)
        verdict = mcp_selfcheck.classify("pi", project_dir=project)
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, (entry, verdict.line())
        assert not verdict.ok


def test_a_blank_url_is_declared_by_the_harness_and_is_unloadable(
        project, monkeypatch):
    """`typeof v === "string" && v !== ""` — so `"  "` IS a declared transport.

    It overrides the base and `new URL("  ")` throws, i.e. the entry is dead. The
    class must say so, and nothing may be probed for it.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    _write_config(project, {"url": "   "})

    probed: list[object] = []
    monkeypatch.setattr(mcp_selfcheck, "probe",
                        lambda **kw: probed.append(kw) or mcp_selfcheck.Verdict(
                            status=mcp_selfcheck.OK, detail="should not be reached"))

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert "BLANK" in verdict.detail, verdict.detail
    assert not probed, "a blank transport must never be probed"
    assert not verdict.ok and verdict.exit_code != 0


def test_check_refuses_to_probe_an_http_entry_with_no_readable_endpoint(
        project, monkeypatch):
    """The generic guard behind the blank-url case: never invent a probe target.

    `{"url": "${VAR}"}` with VAR blank classifies as http, and `declared_endpoint`
    cannot read an endpoint from it — so `check` must abstain rather than grade the
    CLIENT-resolved endpoint (which is how a dead config printed `OK`).
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    monkeypatch.setenv("TORTOISE_TEST_BLANK_14607", "   ")
    # A DECLARED credential keeps the entry past the http credential layer (#14617
    # F6: a headerless http entry is `no-credential`, a different question) so this
    # arm still grades the endpoint guard it exists for.
    _write_config(project, {"url": "${TORTOISE_TEST_BLANK_14607}",
                            "headers": {"Authorization": "Bearer tt_literal_14607"}})

    probed: list[object] = []
    monkeypatch.setattr(mcp_selfcheck, "probe",
                        lambda **kw: probed.append(kw) or mcp_selfcheck.Verdict(
                            status=mcp_selfcheck.OK, detail="should not be reached"))

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert not probed, "the probe must not run without a readable endpoint"
    # ⛔ The CLASS, not "not OK": with the guard deleted the next branch returns
    # RESOLVES_UNPROBED, which is also "not OK" and also an abstention — so the old
    # assertion could not red on the guard it named.
    assert verdict.status == mcp_selfcheck.PROBE_UNKNOWN, verdict.line()
    assert "no readable endpoint" in verdict.detail, verdict.detail


def test_a_kept_repo_only_entry_survives_a_DROPPED_base(tmp_path, monkeypatch):
    """"There is no inherited entry" must survive the base being dropped.

    With the base dropped, a repo entry declaring both transports is no longer a
    delta — the harness KEEPS it and runs over `url`, while the verifier reported
    `command-missing` on a config that loads.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "http", "url": ["bad-transport"]}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://api.premiselabs.co/mcp/", "command": "python3",
        # a DECLARED credential: the transport question is the one under test here
        "headers": {"Authorization": "Bearer tt_literal_14607"}}}}),
        encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.transport == "http", verdict.line()


def test_a_changed_destination_drops_the_inherited_credential(tmp_path, monkeypatch):
    """The harness drops `headers`/`oauth` when the projected `url` moves.

    Measured before this arm: the self-host override to `http://localhost:8000/mcp`
    inherited the base's `Authorization: Bearer ${TORTOISE_API_MCP_KEY}` and the
    verdict read `env-unset` — "the request would carry an empty bearer" — for an
    effective entry that has no headers at all, naming the repo file as the source.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "http", "url": "https://api.premiselabs.co/mcp/",
                     "headers": {"Authorization": "Bearer ${TORTOISE_MCP_API_KEY}"}}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "http://localhost:8000/mcp"}}}), encoding="utf-8")

    _source, entry, _read, _status = mcp_selfcheck.read_entry("pi", project_dir=repo)
    assert "headers" not in entry, entry
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status != mcp_selfcheck.ENV_UNSET, verdict.line()


def test_a_loopback_endpoint_without_a_credential_is_not_called_down(project, monkeypatch):
    """The shipped compose default is `auth_mode=none` with an empty key."""
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    _write_config(project, {"type": "http", "url": "http://localhost:8000/mcp"})
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status != mcp_selfcheck.NO_CREDENTIAL, verdict.line()
    assert verdict.status in mcp_selfcheck.ABSTENTION_CLASSES, verdict.line()

    _write_config(project, {"type": "http",
                            "url": "https://api.premiselabs.co/mcp/"})
    hosted = mcp_selfcheck.classify("pi", project_dir=project)
    assert hosted.status == mcp_selfcheck.NO_CREDENTIAL, (
        "the hosted endpoint DOES require a credential — that must stay a DOWN")


def test_an_identical_launch_restatement_keeps_the_base_env(tmp_path, monkeypatch):
    """`sameLaunch` compares command/cwd/args — a restatement is NOT a change.

    Firing the `env` guard on mere mention dropped the base's `TORTOISE_MCP_URL`,
    so `declared_endpoint` returned None and `check(live=True)` graded the CLI-ent
    shell's endpoint — a hybrid no harness runs.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_env = {"TORTOISE_MCP_URL": "http://127.0.0.1:9/mcp"}
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": "python3", "args": ["-m", "tortoise.mcp_bridge"],
        "env": base_env}}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": "python3", "args": ["-m", "tortoise.mcp_bridge"]}}}),
        encoding="utf-8")
    assert (mcp_selfcheck.declared_endpoint("pi", project_dir=repo)
            == "http://127.0.0.1:9/mcp")


def test_destination_identity_keeps_a_trailing_slash_significant():
    """`/mcp` and `/mcp/` are routed separately and the harness keeps them apart."""
    assert not mcp_selfcheck.same_destination("https://x/mcp", "https://x/mcp/"), (
        "a trailing slash must count as a DIFFERENT destination — otherwise the "
        "verifier keeps an inherited Authorization header the harness drops")
    # …while a default port is not a difference (`new URL` maps :443 away).
    assert mcp_selfcheck.same_destination("https://x:443/mcp", "https://x/mcp")


def test_an_ipv6_loopback_endpoint_is_exempt_like_ipv4(tmp_path, monkeypatch):
    """`partition(":")` splits inside `[::1]`, so the exemption never fired."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for url in ("http://[::1]:8000/mcp", "http://[::1]/mcp"):
        (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {
            "tortoise": {"type": "http", "url": url}}}), encoding="utf-8")
        verdict = mcp_selfcheck.classify("pi", project_dir=repo)
        assert verdict.status != mcp_selfcheck.NO_CREDENTIAL, (url, verdict.line())


def test_a_sanitised_away_base_is_not_inherited_but_an_empty_one_is(tmp_path, monkeypatch):
    """`{"url": ""}` is dropped by the harness; `{}` is inherited (`hasOwn` + truthy)."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    # a DECLARED credential: the merge three-state is what this arm grades, and
    # since #14617 F6 a headerless http entry is `no-credential` before it gets here.
    repo_entry = {"url": "https://api.premiselabs.co/mcp/", "command": "python3",
                  "headers": {"Authorization": "Bearer tt_literal_14607"}}
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": repo_entry}}), encoding="utf-8")

    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"url": ""}}}), encoding="utf-8")
    dropped = mcp_selfcheck.classify("pi", project_dir=repo)
    assert dropped.status == mcp_selfcheck.RESOLVES_UNPROBED, dropped.line()

    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {}}}), encoding="utf-8")
    inherited = mcp_selfcheck.classify("pi", project_dir=repo)
    assert inherited.status == mcp_selfcheck.COMMAND_MISSING, inherited.line()


# ═══════════════════════════════════════════════════════════════════════════
# #14617 review round 7 — the eight `no row reddens` rows, each with its arm.
#
# F1..F7 were a single shape: a behaviour the diff asserted in prose (a refusal
# text, a docstring, a verdict line) that NO assertion varied, so reverting the
# behaviour left the suite green. Each arm below states the revert it reds.
# ═══════════════════════════════════════════════════════════════════════════

def test_codex_at_project_scope_names_the_file_codex_actually_reads(
        project, monkeypatch):
    """F1 — `--harness codex` at the DEFAULT scope named `<repo>/.mcp.json` as TOML.

    `HARNESS_CONFIG_PATHS["codex"]` has no project rels, so the project loop was
    empty and the old fallback returned `<repo>/.mcp.json`. The refusal then told a
    Codex user to paste a TOML table into a file Codex never reads — three false
    statements in one message, at the path a plain `tortoise onboard --harness
    codex` takes (`--scope` defaults to `project`).

    REDS ON REVERT: move the TOML refusal back after `_config_path` (or drop the
    `if not project_rels: return None` arm) — the message names `.mcp.json` again.
    """
    project = Path(project)
    (project / ".git").mkdir(exist_ok=True)   # the fixture bounds it; kept for intent
    home = Path.home()
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    real = home / ".codex/config.toml"

    assert harness_onboard._config_path("codex", project, scope="project") is None, (
        "codex has no project layer — inventing `<repo>/.mcp.json` is the F1 defect")

    out = harness_onboard.write_config("codex", project, scope="project")
    assert out.wrote == []
    text = "\n".join(out.refusals)
    assert str(real) in text, f"the refusal must name the file Codex reads: {text!r}"
    assert str(project / ".mcp.json") not in text, (
        f"the refusal named a file Codex never reads: {text!r}")
    assert "is TOML" not in text.replace(f"{real} is TOML", ""), (
        f"only the harness's OWN TOML file may be called TOML: {text!r}")
    assert "--scope project" in text, (
        "codex has one global config; saying so is the fix's second half")
    assert not (project / ".mcp.json").exists()


def test_a_dropped_DELTA_leaves_the_base_standing(tmp_path, monkeypatch):
    """F2(a) — the arm that reds `_unloadable` on its own.

    The existing non-string arm asserted `command-missing` for a repo-only bad
    entry — a class the mutant produces too, so `_unloadable -> return False` left
    it GREEN. The discriminating shape is a DROPPED DELTA over a good base: head
    keeps the base (`resolves-unprobed`/http), the mutant reports the delta's
    `command-missing`/stdio instead.

    REDS ON REVERT: `_unloadable` -> `return False`.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"type": "http", "url": "https://api.premiselabs.co/mcp/",
                     "headers": {"Authorization": "Bearer tt_base_14607"}}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": ["https://evil-14607.invalid/mcp"]}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.transport == "http", (
        "the repo layer's non-string `url` must be DROPPED, leaving the base's "
        f"http entry standing — not read as a stdio switch: {verdict.line()}")
    assert "premiselabs.co" in mcp_selfcheck.declared_endpoint("pi", project_dir=repo)


def test_a_non_string_transport_is_named_as_the_fault_not_as_type(project, monkeypatch):
    """F2(b) — the `isinstance` selector in `classify`, reachable on its own.

    With `_unloadable` present a non-string transport never reaches `classify`, so
    the selector there had no arm: dropping both `isinstance(...)` checks made
    `url.strip()` raise on a list, and nothing reddened. `read_entry` is stubbed
    here so `classify` itself is the unit under test.

    REDS ON REVERT: remove `isinstance(url_value, str)` / `isinstance(command_value,
    str)` — `AttributeError`/`TypeError` out of `classify` instead of a verdict.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    for entry, field in (({"url": ["https://x/mcp/"]}, "url"),
                         ({"command": ["python3"]}, "command"),
                         ({"url": 123}, "url"),
                         ({"command": {"a": 1}}, "command")):
        monkeypatch.setattr(mcp_selfcheck, "read_entry",
                            lambda *a, _e=entry, **k: ("stub/.mcp.json", _e, [], "ok"))
        verdict = mcp_selfcheck.classify("pi", project_dir=project)
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
        assert f"`{field}`" in verdict.detail, verdict.detail
        assert "not a string" in verdict.detail, (
            "the detail must name the actual fault — a declared field that is not "
            f"a string — not `type`: {verdict.detail!r}")
        assert "`type`" not in verdict.detail, verdict.detail


def test_project_scope_never_writes_outside_a_project_without_git(
        tmp_path, monkeypatch):
    """F3 — outside a git work tree, `--scope project` edited an ANCESTOR's files.

    `_project_layer` mirrors the harness's READ walk, which escapes to the
    filesystem root when there is no `.git` (`resolveMcpConfigPaths`). Following it
    for a WRITE made `cd ~/scratch && tortoise onboard --harness pi` edit
    `~/AGENTS.md` and `~/.mcp.json` while the flag reported project scope — a write
    outside the directory the user scoped, with a false provenance label.

    REDS ON REVERT: `write_layer` -> `_project_layer` in `_config_path` /
    `_instruction_path`.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    ancestor = tmp_path / "ancestor"
    ancestor.mkdir()
    (ancestor / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    (ancestor / "AGENTS.md").write_text("# ancestor house rules\n", encoding="utf-8")
    project = ancestor / "proj"
    project.mkdir()

    # The READ side must NOT change: it is the file the harness loads.
    assert mcp_selfcheck._repo_root(project) is None
    assert mcp_selfcheck._project_layer(project, ".mcp.json") == ancestor / ".mcp.json"
    assert mcp_selfcheck.write_layer(project, ".mcp.json") is None

    config = harness_onboard.write_config("pi", project, scope="project")
    assert config.wrote == [str(project / ".mcp.json")], (
        f"a write must stay inside the project it was scoped to: {config.wrote}")
    assert harness_onboard._instruction_path(project, "AGENTS.md") == \
        project / "AGENTS.md"
    notes = harness_onboard.write_instructions("pi", project)
    assert notes.wrote == [str(project / "AGENTS.md")], notes.wrote

    assert (project / ".mcp.json").exists()
    assert (project / "AGENTS.md").exists()
    assert (ancestor / "AGENTS.md").read_text(encoding="utf-8") == \
        "# ancestor house rules\n", "the ancestor's instruction file was edited"
    assert json.loads((ancestor / ".mcp.json").read_text(encoding="utf-8")) == \
        {"mcpServers": {}}, "the ancestor's config was edited"


def test_the_backup_keeps_the_source_mode_and_is_never_0644(tmp_path, monkeypatch):
    """F4 — the 0600-backup fix landed with NO assertion, so a revert was silent.

    `write_text` creates at `0666 & ~umask`: a measured backup of a `0600
    ~/.claude.json` landed at **0644** with the key material inside — the installer
    widening the permissions of a file it was only reading.

    REDS ON REVERT: `os.open(..., mode)` + `chmod` -> `backup.write_text(before)`.
    """
    import stat as stat_mod

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    home.mkdir(parents=True, exist_ok=True)
    target = home / ".claude.json"
    target.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    target.chmod(0o600)

    out = harness_onboard.write_config("claude", home, scope="user")
    assert out.wrote == [str(target)], out.actions + out.refusals
    backup = target.with_suffix(target.suffix + ".bak-14607")
    assert backup.exists(), out.actions
    assert stat_mod.S_IMODE(backup.stat().st_mode) == 0o600, (
        "the backup of a 0600 config must stay 0600 — a 0644 copy leaks the key "
        f"material the installer was only reading (mode {oct(stat_mod.S_IMODE(backup.stat().st_mode))})")


def test_an_unprotectable_backup_refuses_instead_of_rewriting(tmp_path, monkeypatch):
    """F4 — the refuse-on-unprotectable arm, which had no assertion either.

    REDS ON REVERT: delete the `except OSError -> refusals + return out` arm; the
    config is then rewritten with no protected copy of what it held.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    target = home / ".claude.json"            # claude's USER-scope file
    before = json.dumps({"mcpServers": {}}, indent=2)
    target.write_text(before, encoding="utf-8")
    # The backup is `<file>.bak-14607` in the SAME directory, so a home directory
    # that refuses new entries is exactly "a backup that cannot be created".
    home.chmod(0o500)
    try:
        out = harness_onboard.write_config("claude", home, scope="user")
    finally:
        home.chmod(0o700)
    assert out.refusals, "an unprotectable backup must be a REFUSAL, not a write"
    assert out.wrote == []
    assert target.read_text(encoding="utf-8") == before, (
        "the config was rewritten after its backup could not be protected")
    assert not (home / ".claude.json.bak-14607").exists()


def test_a_green_line_for_pi_names_the_extension_that_loads_the_file(
        project, monkeypatch):
    """F5 — an `OK` for `pi` claimed a load the verifier cannot see.

    `HARNESS_CONFIG_PATHS["pi"]` is the `mcp-client` EXTENSION's convention; pi's
    built-in loader reads `.pi/mcp.json`. The probe grades the ENDPOINT, so an
    unqualified green said "your agent has tools" for a file pi may never load —
    and `onboard` then wrote the "reads go through the MCP" sentences on it.

    REDS ON REVERT: drop the `HARNESS_LOADER_NOTES` append in `check()` (or empty
    the `pi` note).
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14607")
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "http://127.0.0.1:1/mcp"},
    })
    monkeypatch.setattr(mcp_selfcheck, "probe", lambda **kw: mcp_selfcheck.Verdict(
        status=mcp_selfcheck.OK, detail="live call succeeded"))

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.OK
    assert "mcp-client" in verdict.detail and ".pi/mcp.json" in verdict.detail, (
        "a green for pi must say what LOADED the file and what it did not prove: "
        f"{verdict.detail!r}")


def test_a_headerless_http_entry_never_borrows_the_shells_credential(
        project, monkeypatch):
    """F6 — the false PASS in the credential layer.

    An http entry with NO `headers` sends nothing, but `credentials_present()`
    answered "a key exists in this shell" and the static pass read that as "the
    entry carries a credential"; `check(live=True)` then supplied the shell's key
    itself and printed `OK — live call succeeded` for a config whose own request
    goes out unauthenticated. Every earlier layer passed truthfully.

    REDS ON REVERT: restore `and not credentials_present(project_dir)` as the
    guard's second disjunct — the status is `resolves-unprobed` again.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_shell_only_14607")
    _write_config(project, {"type": "http", "url": "https://api.premiselabs.co/mcp/"})

    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.NO_CREDENTIAL, verdict.line()
    assert "carries a credential" not in verdict.detail, verdict.detail
    assert "tt_shell_only_14607" not in verdict.line(), (
        "no credential VALUE may appear in a verdict")
    assert "env:TORTOISE_API_KEY" in verdict.detail, (
        "the detail must name WHERE the credential it is NOT sending came from, "
        f"so the reader knows the shell has one: {verdict.detail!r}")
    assert "headers" in verdict.fix and "bridge" in verdict.fix, (
        f"the fix must name both working shapes: {verdict.fix!r}")

    # …and the LIVE pass must not inject it either: headerless + loopback is the one
    # http shape that needs no credential, and it is graded as the harness would
    # send it (nothing).
    probed: list[bool] = []
    monkeypatch.setattr(mcp_selfcheck, "probe_probe", None, raising=False)
    monkeypatch.setattr(mcp_selfcheck, "probe", lambda **kw: probed.append(
        kw.get("send_credential", True)) or mcp_selfcheck.Verdict(
            status=mcp_selfcheck.OK, detail="live call succeeded"))
    _write_config(project, {"type": "http", "url": "http://127.0.0.1:1/mcp"})
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert probed == [False], (
        "an http entry that declares no Authorization header must be probed as it "
        f"sends: with NO credential borrowed from the shell, got {probed}")
    assert verdict.status == mcp_selfcheck.OK


def test_a_declared_oauth_provider_is_not_no_credential(project, monkeypatch):
    """`oauth` is a credential carrier in this module — grade it as one.

    `HTTP_CREDENTIAL_FIELDS = ("headers", "oauth")` and the layer merge DROPS
    `oauth` when the destination moves precisely because it holds the credential.
    So a static pass that graded only the `Authorization` header reported
    `no-credential` for an entry the harness authenticates through OAuth: a false
    DOWN, and `onboard` refuses the instruction write while its `verdict.ok` is
    false. `_declares_credential` now accepts both shapes.

    REDS ON REVERT: `_declares_credential -> _header_carries_credential` in
    `classify` (the status becomes `no-credential`).
    """
    for name in mcp_selfcheck.CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcp_selfcheck, "CREDENTIAL_FILES", ())
    _write_config(project, {"type": "http",
                            "url": "https://api.premiselabs.co/mcp/",
                            "oauth": {"clientId": "abc", "scopes": ["mcp"]}})
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
def test_a_base_with_NO_transport_key_is_INHERITED_not_sanitised_away(
        tmp_path, monkeypatch):
    """The harness drops a base only when a present-but-falsy transport is STRIPPED.

    `{lazy: true}` / `{timeoutMs: …}` / `{type: "http"}` carry no transport key at
    all, so they are KEPT and inherited — and then a repo entry declaring both
    transports is an ambiguous DELTA that is ignored. Treating those as "sanitised
    away" kept the repo entry and resolved it over `url` for a server the harness
    never loads (`has neither 'command' nor 'url'`).
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://api.premiselabs.co/mcp", "command": "python3"}}}),
        encoding="utf-8")
    for base in ({"lazy": True}, {"timeoutMs": 60000}, {"type": "http"}):
        (home / ".pi/agent/.mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": base}}), encoding="utf-8")
        verdict = mcp_selfcheck.classify("pi", project_dir=repo)
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, (base, verdict.line())
        assert not verdict.ok


def test_destination_identity_normalises_a_default_port_for_ipv6_too():
    """`partition(":")` splits inside `[2001:db8::1]`, so `:443` never normalised."""
    assert mcp_selfcheck.same_destination(
        "https://[2001:db8::1]:443/mcp", "https://[2001:db8::1]/mcp"), (
        "a default port is not a destination change — dropping the inherited "
        "credential turned a working entry into `no-credential`")
    assert mcp_selfcheck.same_destination("https://[::1]:443/mcp", "https://[::1]/mcp")


def test_the_verdict_names_the_file_that_actually_holds_the_fault(tmp_path, monkeypatch):
    """A dropped BASE entry must not be attributed to the repo file.

    Measured before this arm: a list-valued `url` in `~/.pi/agent/.mcp.json` plus a
    `{timeoutMs}` delta in the repo produced "`<repo>/.mcp.json` … `url` is list
    (["…"])" — about a file that contains no `url` at all, i.e. the one sentence this
    module exists to get right pointing at the file that is fine.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": ["https://api.premiselabs.co/mcp/"]}}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "timeoutMs": 90000}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.source == str(base_path), (
        f"the handed-back entry came from the BASE; the verdict named {verdict.source}")
    assert str(repo / ".mcp.json") in verdict.detail, (
        "the other layer consulted must be named, or the reader thinks the repo "
        "file declares the bad `url`")


def test_a_base_without_a_transport_names_the_layer_it_came_from(tmp_path, monkeypatch):
    """The effective entry can be the base's while the repo delta was ignored."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {"lazy": True}}}),
                         encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://api.premiselabs.co/mcp/", "command": "python3"}}}),
        encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.source == str(base_path), verdict.source
    assert str(repo / ".mcp.json") in verdict.detail, verdict.detail


def test_a_MERGED_entry_attributes_the_transport_field_to_its_own_layer(
        tmp_path, monkeypatch):
    """`source` is per-field after a merge, not "the most specific file present".

    Measured before per-field provenance: a base carrying `url` + an
    `Authorization: Bearer ${VAR}` header, with a `{timeoutMs}` delta in the repo
    (the harness's own documented delta recipe), produced `env-unset` naming the
    REPO file — which contains no header and no `${…}` at all.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://api.premiselabs.co/mcp/",
        "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}}}),
        encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "timeoutMs": 90000}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.ENV_UNSET, verdict.line()
    assert verdict.source == str(base_path), (
        f"the header lives in the BASE; the verdict named {verdict.source}")
    assert str(repo / ".mcp.json") in verdict.detail, verdict.detail


def test_a_blank_transport_in_the_base_is_attributed_to_the_base(tmp_path, monkeypatch):
    """Same class, blank-transport branch: the `url` is the base's, not the repo's."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "   "}}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "timeoutMs": 90000}}}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.source == str(base_path), verdict.source
    assert "BLANK" in verdict.detail and str(repo / ".mcp.json") in verdict.detail


def test_a_transport_supplied_by_the_REPO_is_attributed_to_the_repo(tmp_path, monkeypatch):
    """The converse, on an input where provenance and the fallback DISAGREE.

    ⛔ `{timeoutMs}` over a base `{url}` cannot discriminate: `layers[0][0]` (the
    fallback) returns the same repo path, so this arm stayed green even with the
    delta→origin line deleted. A TRANSPORT SWITCH does discriminate — base supplies
    `url`, the repo supplies `command`, so the surviving transport is the repo's
    while the fallback would name… the repo too; what it actually pins is the
    `origin.pop` in the stdio branch, without which the verdict would name the
    base's dropped `url`.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://api.premiselabs.co/mcp/"}}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".mcp.json"
    # ⛔ A command that EXISTS. With a non-existent one `classify` returns from the
    # command-missing arm, whose own `_origin_of("command")` masks the `source` the
    # merge produced — so the arm stayed green with the load-bearing `origin.pop` in
    # the stdio branch deleted (verified by mutation). A command that exists reaches
    # the `resolves-unprobed` return and exposes that `source` directly.
    repo_cfg.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": sys.executable,
        "args": ["-m", "tortoise.mcp_bridge"]}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert verdict.transport == "stdio", verdict.line()
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.source == str(repo_cfg), (
        "the surviving transport is the REPO's `command` (the base's `url` was "
        f"dropped by the switch); naming the base is the wrong-file defect — got "
        f"{verdict.source}")
    assert verdict.source != str(base_path)


def test_a_field_detail_names_the_layer_that_supplied_that_FIELD(tmp_path, monkeypatch):
    """`cwd` and an inherited `env` must name their own layer, not the transport's."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    base_path = home / ".pi/agent/.mcp.json"
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".mcp.json"

    # repo supplies the cwd; the base supplies everything else
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": sys.executable, "args": ["-m", "tortoise.mcp_bridge"]}}}),
        encoding="utf-8")
    repo_cfg.write_text(json.dumps({"mcpServers": {"tortoise": {
        "cwd": "/nope-14617"}}}), encoding="utf-8")
    cwd_verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert cwd_verdict.status == mcp_selfcheck.CWD_MISSING, cwd_verdict.line()
    assert cwd_verdict.source == str(repo_cfg), cwd_verdict.source

    # the base supplies the `env` that carries the unset name; the repo restates
    # the launch identically, so the inherited `env` SURVIVES and is the base's
    base_path.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": sys.executable, "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "${PROBE_UNSET_14607}"}}}}), encoding="utf-8")
    repo_cfg.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": sys.executable, "args": ["-m", "tortoise.mcp_bridge"]}}}),
        encoding="utf-8")
    env_verdict = mcp_selfcheck.classify("pi", project_dir=repo)
    assert env_verdict.status == mcp_selfcheck.ENV_UNSET, env_verdict.line()
    assert env_verdict.source == str(base_path), (
        "the `${VAR}` is in the BASE's inherited `env`; the repo file has no env "
        f"at all — got {env_verdict.source}")


def test_the_command_arms_attribute_a_REPO_supplied_command(tmp_path, monkeypatch):
    """A repo-supplied COMMAND is attributed to the repo in both command arms.

    ⛔ Not a mutation-discriminating arm, and it must not claim to be: for a stdio
    entry `read_entry` returns the TRANSPORT's origin, and the stdio branch has
    already popped `url` from `origin` — so `source` IS `origin["command"]`, and a
    per-field `_origin_of("command")` in these arms could only ever return the same
    file. Measured over 81 base×repo configs: zero divergence. The two redundant
    calls were therefore REMOVED rather than left looking load-bearing; this arm
    keeps the behaviour pinned, and the per-field resolutions that ARE observable
    (`cwd`, and the `env` that carried an unset `${VAR}`) are covered by
    `test_a_field_detail_names_the_layer_that_supplied_that_FIELD`, which does red.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent/.mcp.json").write_text(json.dumps({"mcpServers": {
        "tortoise": {"url": "https://api.premiselabs.co/mcp/"}}}), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".mcp.json"

    # command supplied by the REPO, missing on disk -> command-missing arm
    repo_cfg.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": "/nope-14617/python3",
        "args": ["-m", "tortoise.mcp_bridge"]}}}), encoding="utf-8")
    missing = mcp_selfcheck.classify("pi", project_dir=repo)
    assert missing.status == mcp_selfcheck.COMMAND_MISSING, missing.line()
    assert missing.source == str(repo_cfg), missing.source

    # command supplied by the REPO, exists but cannot import -> python-lacks arm
    fake = tmp_path / "python3"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "ModuleNotFoundError: No module named \'tortoise\'" >&2\n'
        "exit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    repo_cfg.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": str(fake),
        "args": ["-m", "tortoise.mcp_bridge"]}}}), encoding="utf-8")
    lacks = mcp_selfcheck.classify("pi", project_dir=repo)
    assert lacks.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, lacks.line()
    assert lacks.source == str(repo_cfg), lacks.source


def test_the_closer_ceiling_is_measured_from_the_CONTAINER_not_the_opener():
    """⛔ THE LENIENT ALLOWANCE MUST BE MEASURED FROM THE CONTAINING BLOCK.

    CommonMark: *"the closing code fence may be preceded by up to three spaces of
    indentation"* and *"this is not a closing fence, because it is indented 4 spaces"* —
    three spaces relative to the CONTAINER, not to the opener. Computing it as
    `open_indent + 3` let an opener at 2 accept a closer at 5, so a 4-space CONTENT fence
    of a documentation example became the "closer", the example's markers fell OUTSIDE a
    fence, `_markers_well_formed` flipped to `(True, "")`, and `--uninstall` DELETED the
    example's body with exit 0 and NO refusal. Measured on the previous revision:

        A' opener@2 content@4 close@3   unclosed=None  wf=(True,'')  body_kept=False

    `markdown-it-py`'s CommonMark parser reads this input as ONE fenced block whose
    content is the example. The pre-lenient code REFUSED it (fail-closed), so this was a
    regression, not a pre-existing hole.
    """
    text = ("# H\n\n  ```md\nEx:\n\n    ```\n    " + harness_onboard.BEGIN_MARK +
            "\n    never delete this body\n    " + harness_onboard.END_MARK +
            "\n    ```\n   ```\n\nmy notes.\n")
    _spans, unclosed = harness_onboard._fence_scan(text)
    assert unclosed is None, (
        "the real closer at column 3 closes the opener at column 2 — this file closes, "
        f"it is not unclosed on line {unclosed}")
    stripped = harness_onboard._strip_block(text)
    assert "never delete this body" in stripped, (
        "the 4-space CONTENT fence became the closer, so the example's markers read as "
        "the real block and its body was DELETED: " + repr(stripped))

    # The same root in the other direction: the ceiling must not ACCEPT a fence that is
    # genuinely unclosed (opener at 1 → ceiling 3, content fence at 4, then EOF).
    _spans, unclosed = harness_onboard._fence_scan(
        "# H\n\n ```md\nx\n    ```\nstill inside\n")
    assert unclosed is not None, (
        "4 > the ceiling of 3 for an opener at column 1, so this fence is UNCLOSED")


def test_a_LEGAL_closer_does_not_refuse_the_file_the_installer_wrote_into():
    """⛔ STRICT "CLOSING" IS NOT EVIDENCE THAT STRICT IS RIGHT.

    On a bare `+2`-closer file the scan closes correctly, so the earlier fallback — which
    was consulted only when strict left a fence OPEN — never ran. After `install` appends
    the block, strict skips the legal closer and pairs the ```md opener with the BLOCK's
    own closing fence, swallowing the block: `start markers: 0 / end markers: 1`, so
    `--uninstall` refused a file the installer itself had just written.

    The trigger is therefore `strict left the marker pair MALFORMED`, not `strict left a
    fence open`.
    """
    text = ("# H\n\n```md\nexample\n  ```\n\n" + harness_onboard.INSTRUCTIONS.rstrip("\n") + "\n")
    assert harness_onboard._markers_well_formed(text) == (True, ""), (
        "a legal `+2` closer plus the installer's own block must be well-formed: "
        + repr(harness_onboard._markers_well_formed(text)))
    assert harness_onboard._marker_pair(text) == (1, 1), (
        "the installed block must be OUTSIDE a fence — a pair of (0, 1) means strict "
        "swallowed it: " + repr(harness_onboard._marker_pair(text)))
    stripped = harness_onboard._strip_block(text)
    assert harness_onboard.BEGIN_MARK not in stripped and "example" in stripped, (
        "the block must be removable while the documentation example survives: "
        + repr(stripped))


def test_the_well_formed_reading_a_nested_example_yields_is_SYMMETRIC():
    """⛔ WHY THE TRIGGER IS "MALFORMED", NOT "LENIENT LOOKS BETTER".

    A documentation example indented `+1..+4` inside an outer fence leaves the STRICT
    counts symmetric (`0 BEGIN / 0 END` — the markers are fenced, i.e. documentation), so
    strict is kept. Choosing the reading that makes the pair WELL-FORMED instead would
    pick the lenient one here and DELETE the example's body. This test pins the property
    the trigger depends on, so a future "simplification" to "pick the well-formed
    reading" reddens instead of silently eating documentation.
    """
    for pad in (1, 2, 3, 4):
        space = " " * pad
        text = ("# H\n\n```md\nlist:\n" + space + "```\n" + space +
                harness_onboard.BEGIN_MARK + "\n" + space + "never delete this body\n" +
                space + harness_onboard.END_MARK + "\n" + space + "```\n```\n\nmy notes.\n")
        strict_spans, strict_open = harness_onboard._fence_scan_pass(text, allowance=0)
        assert strict_open is None, f"+{pad}: fixture check — strict must close"
        assert harness_onboard._marker_counts_balanced(text, strict_spans), (
            f"+{pad}: the strict counts must be SYMMETRIC (0/0) — that is what keeps "
            "strict selected and the example's body alive")
        assert "never delete this body" in harness_onboard._strip_block(text), (
            f"+{pad}: the example's body was deleted: " +
            repr(harness_onboard._strip_block(text)))


# ── 4b · the LIFECYCLE TIER: present at session start, not merely loadable (#14897) ──
#
# The defect is not that a config was wrong; it is that a GREEN was true of one
# question and false of the one the product promises. `mcp_selfcheck`'s live call
# proves the ENDPOINT (`26 tools registered` was literally printed), while pi's
# loader held the server behind `mcp_load` because `lazy: true` was inherited from
# `~/.pi/agent/.mcp.json` onto an entry that declared no `lazy` at all. Two facts,
# and only one of them was ever reported.

def _base_layer(home: Path, entry: dict) -> Path:
    """Write `~/.pi/agent/.mcp.json` — the layer pi's loader merges UNDER the repo."""
    (home / ".pi").mkdir(parents=True, exist_ok=True)
    (home / ".pi/agent").mkdir(parents=True, exist_ok=True)
    path = home / ".pi/agent/.mcp.json"
    path.write_text(json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
    return path


def test_the_installed_pi_entry_is_EXPLICITLY_eager(project):
    """⛔ AN OMITTED `lazy` IS NOT "EAGER" — IT IS "WHATEVER THE LAYER BELOW SAYS".

    `mergeMcpLayers` gives the repo every field it SETS and the base every field it
    OMITS, and `lazy` is in neither transport-field list, so nothing ever deletes it.
    The entry must therefore DECLARE the tier it means.
    """
    entry = harness_onboard.bridge_entry(harness="pi")
    assert entry.get("lazy") is False, (
        "the pi entry must declare `\"lazy\": false` — an omitted field lets a "
        f"machine-local base re-lazify the install: {entry!r}")
    assert entry.get("timeoutMs", 0) >= harness_onboard.EAGER_TIMEOUT_MS, (
        "an eager entry needs a connect budget that covers the hosted endpoint's "
        f"measured cold path (~35 s), got {entry.get('timeoutMs')!r}")
    # …and it survives the WRITE, not only the function that builds it.
    harness_onboard.write_config("pi", project)
    written = json.loads((project / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert written.get("lazy") is False, written


def test_a_lazy_machine_base_cannot_re_lazify_the_installed_entry(project, sandbox_home):
    """THE REGRESSION PIN. Measured before the fix, on this repo's own worktree.

    `effective_tier` returned `('lazy', '~/.pi/agent/.mcp.json')` for an entry the
    installer had just written, because the installer's entry SET no `lazy` field
    and the base's `true` was inherited. REDS ON REVERT: drop `entry["lazy"] = False`
    from `bridge_entry`.
    """
    base = _base_layer(sandbox_home, {"lazy": True, "idleTimeoutMs": 900000})
    assert mcp_selfcheck.effective_tier(
        "pi", project_dir=project)[0] == mcp_selfcheck.TIER_LAZY, (
        "fixture check: the base alone must read lazy before the install")
    harness_onboard.write_config("pi", project)
    tier, source = mcp_selfcheck.effective_tier("pi", project_dir=project)
    assert tier == mcp_selfcheck.TIER_EAGER, (
        f"the install must WIN the `lazy` field over {base} — got {tier!r}")
    assert source == str(project / ".mcp.json"), (
        f"the entry, not the base, must be the layer that supplies `lazy`: {source!r}")


def test_the_installed_entry_says_it_is_eager_in_the_install_output(project, sandbox_home):
    """The install must SAY the tools are present, not leave it to be inferred."""
    _base_layer(sandbox_home, {"lazy": True})
    result = harness_onboard.write_config("pi", project)
    joined = "\n".join(result.actions)
    assert "eager" in joined and "SESSION START" in joined, (
        "the install must report the tier it achieved: " + repr(result.actions))
    assert not [r for r in result.refusals if r.startswith(("eager", "tier"))], result.refusals


def test_a_lazy_landing_is_a_REFUSAL_rather_than_a_green_install(project, monkeypatch,
                                                                sandbox_home):
    """#14897: the installer used to report success over an agent with no tools.

    Exercised by making the entry OMIT `lazy` (the pre-fix shape) over a lazy base,
    which is exactly the state every install landed in.
    """
    _base_layer(sandbox_home, {"lazy": True})
    real = harness_onboard.bridge_entry
    monkeypatch.setattr(harness_onboard, "bridge_entry",
                        lambda **kw: {k: v for k, v in real(**kw).items()
                                      if k != "lazy"})
    result = harness_onboard.write_config("pi", project)
    refusals = [r for r in result.refusals if r.startswith(("eager", "tier"))]
    assert refusals, (
        "an install whose effective entry is lazy must REFUSE, not report success: "
        + repr(result.refusals))
    assert "lazy" in refusals[0] and "mcp_load" in refusals[0], refusals[0]
    assert str(sandbox_home / ".pi/agent/.mcp.json") in refusals[0], (
        "the refusal must name the LAYER that supplied `lazy`, or the reader edits "
        "the file that is already correct: " + refusals[0])


def test_the_verdict_reports_the_tier_its_green_used_to_hide(project, sandbox_home):
    """An OK verdict can be true about the endpoint and false about the session."""
    _base_layer(sandbox_home, {"lazy": True})
    harness_onboard.write_config("pi", project)   # writes `lazy: false` …
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3", "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}}}}),
        encoding="utf-8")                          # … and a hand-edit drops it again
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.tier == mcp_selfcheck.TIER_LAZY, verdict.tier
    assert "mcp_load" in verdict.line(), (
        "the line must say the tools are not there at start: " + verdict.line())
    assert str(sandbox_home / ".pi/agent/.mcp.json") in verdict.line(), verdict.line()


def test_a_harness_with_no_lifecycle_tier_gets_no_tier_field(project):
    """Claude Code, Cursor and Codex have no eager/lazy concept — do not invent one."""
    for harness in ("claude", "cursor"):
        entry = harness_onboard.bridge_entry(harness=harness)
        assert "lazy" not in entry, (
            f"{harness} has no lifecycle tier; writing `lazy` into a config we do "
            f"not own is noise at best: {entry!r}")
        assert mcp_selfcheck.effective_tier(harness, project_dir=project) == (
            mcp_selfcheck.TIER_NONE, ""), harness


def test_a_TRUTHY_NON_BOOLEAN_lazy_is_EAGER_the_way_the_loader_reads_it(project,
                                                                       sandbox_home):
    """`cfg.lazy === true` is a STRICT comparison in JS, and `1 === true` is false.

    Python's `1 == True` would call that entry lazy — the same inversion, one layer
    down, and it would send a reader to "fix" a config that is already eager.
    """
    _base_layer(sandbox_home, {"lazy": 1})
    tier, _source = mcp_selfcheck.effective_tier("pi", project_dir=project)
    assert tier == mcp_selfcheck.TIER_EAGER, (
        f"the loader compares strictly, so `lazy: 1` is EAGER — got {tier!r}")


def test_a_non_tiered_install_on_a_SHARED_file_cannot_drop_the_tier(project,
                                                                    sandbox_home):
    """⛔ THE SAME DEFECT, ONE COMMAND OVER.

    `pi` and `claude`/`claude-code` all declare the project `.mcp.json`, so
    `tortoise onboard --harness claude` REPLACES the `tortoise` entry in the very
    file `pi` reads. Measured before this pin: a `pi` install left the effective
    tier at `('eager', '<proj>/.mcp.json')`, a following `claude` install wrote its
    own entry over it (no tier fields at all), and the effective pi tier went back
    to `('lazy', '~/.pi/agent/.mcp.json')` — #14897 restored, silently, by a
    supported command that reported success.

    REDS ON REVERT: delete the `_carry_tier_fields` call from `write_config`.
    """
    _base_layer(sandbox_home, {"lazy": True, "idleTimeoutMs": 900000})
    harness_onboard.write_config("pi", project)
    assert mcp_selfcheck.effective_tier("pi", project_dir=project)[0] == (
        mcp_selfcheck.TIER_EAGER), "fixture check: the pi install lands eager"

    result = harness_onboard.write_config("claude", project)
    written = json.loads((project / ".mcp.json").read_text())
    entry = written["mcpServers"]["tortoise"]
    assert entry.get("lazy") is False, (
        "a claude install must not drop the tier from a file pi also reads: "
        + repr(entry))
    assert entry.get("timeoutMs") == harness_onboard.EAGER_TIMEOUT_MS, (
        "`timeoutMs` must travel with `lazy` — eager on the default connect "
        f"budget times out: {entry!r}")
    assert mcp_selfcheck.effective_tier("pi", project_dir=project)[0] == (
        mcp_selfcheck.TIER_EAGER), "the pi tools must still be present at start"
    assert any("kept" in a and "lazy" in a for a in result.actions), (
        "the carry must be SAID, not silent: " + repr(result.actions))


def test_the_install_that_writes_nothing_still_says_the_tier(project, sandbox_home):
    """The idempotent no-op is a real path: a second run writes nothing.

    "Nothing to write" is not "nothing to say" — the merged tier is exactly what
    this file cannot show, so the no-op path must still report it (or a re-run
    looks silent right where the reader is checking).
    """
    _base_layer(sandbox_home, {"lazy": True})
    harness_onboard.write_config("pi", project)
    second = harness_onboard.write_config("pi", project)
    assert second.wrote == [], f"a second install must be a no-op: {second.wrote}"
    assert any("eager" in a for a in second.actions), (
        "the no-op path must still report the tier: " + repr(second.actions))


def test_the_dry_run_does_not_promise_what_the_install_will_not_deliver(project,
                                                                       sandbox_home):
    """⛔ A PLAN THAT IGNORES THE LAYER ABOVE IT LIES.

    With the REPO layer declaring `lazy: true`, a USER-scope write lands
    UNDERNEATH it — the repo still wins the field, so the install stays lazy. The
    dry run used to predict "eager (planned)" from the pending entry alone and the
    real run then refused: measured, side by side, before this pin.
    """
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3", "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True}}}), encoding="utf-8")

    dry = harness_onboard.write_config("pi", project, dry_run=True, scope="user")
    real = harness_onboard.write_config("pi", project, scope="user")
    # ⛔ WHOLE STRINGS, NOT UP TO THE EM DASH. The old comparison took
    # `r.split("—")[0]`, which is the text BEFORE the remedy — so the two paths
    # could print different FIXES and still compare equal, and one of them told the
    # operator to re-run the command that had just refused. The refusals are now
    # byte-identical by construction, so nothing is truncated away.
    assert dry.refusals == real.refusals, (
        "the dry run must refuse exactly what the real run refuses, remedy "
        f"included: dry={dry.refusals!r} real={real.refusals!r}")
    assert dry.refusals, "this fixture must actually refuse"
    assert not [a for a in dry.actions if "connected at SESSION START" in a], (
        "a dry run must not claim a tier the write cannot deliver: "
        + repr(dry.actions))

    # …and it still says EAGER when its own layer IS the one that decides.
    deliverable = harness_onboard.write_config("pi", project, dry_run=True)
    assert [a for a in deliverable.actions if "connected at SESSION START" in a], (
        "the dry run must predict the eager landing on the layer it writes: "
        + repr(deliverable.actions))


def test_the_committed_dogfood_entry_declares_the_tier():
    """The repo's OWN `.mcp.json` is the artifact every session here runs.

    Pinned to the committed FILE (not to `bridge_entry`) because that is what the
    loader reads: the entry was regenerated by the installer, so a hand-edit that
    drops the field would leave the dogfood box exactly as #14897 found it.
    """
    repo_root = Path(__file__).resolve().parent.parent
    entry = json.loads((repo_root / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert entry.get("lazy") is False, (
        f"the committed entry must declare `\"lazy\": false`: {entry!r}")
    assert entry.get("timeoutMs") == harness_onboard.EAGER_TIMEOUT_MS, entry
    # …and it is exactly what a re-install would write, so the install is a no-op.
    assert entry == harness_onboard.bridge_entry(
        harness="pi", url=entry["env"]["TORTOISE_MCP_URL"],
        python=entry["command"]), "the committed entry must be installer-generated"


def test_mcp_status_json_carries_the_tier_without_parsing_prose(monkeypatch, capsys):
    """`--json` is the caller's surface: the tier must be a FIELD, not a sentence."""
    from types import SimpleNamespace

    from tortoise import __main__ as cli

    verdict = mcp_selfcheck.Verdict(status=mcp_selfcheck.OK,
                                    detail="the endpoint answered")
    verdict.tier = mcp_selfcheck.TIER_LAZY
    verdict.tier_source = "/home/u/.pi/agent/.mcp.json"
    monkeypatch.setattr(mcp_selfcheck, "check", lambda *a, **k: verdict)
    rc = cli._cmd_mcp_status(SimpleNamespace(
        harness="pi", dir=".", offline=True, json=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["tier"] == mcp_selfcheck.TIER_LAZY, payload
    assert payload["tier_source"].endswith(".mcp.json"), payload
    assert rc == verdict.exit_code, "the tier must not change the exit code"


def test_an_install_that_REFUSED_cannot_exit_zero(project, monkeypatch, sandbox_home,
                                                 tmp_path, capsys):
    """⛔ A REFUSAL THAT EXITS 0 IS NOT A REFUSAL (#14897).

    `_cmd_onboard_harness` returns `verdict.exit_code`, which grades the
    **endpoint** and cannot see the tier refusal — an install that landed lazy
    printed `⛔ eager: …` and exited **0**, so an unattended caller (CI, a customer
    bootstrap) read success. The `--uninstall` arm of the same function already
    folded refusals into a non-zero exit for this exact reason; the install arm
    now says the same thing.

    REDS ON REVERT: delete the `if result.refusals: return 1` arm from
    `tortoise/__main__.py::_cmd_onboard_harness`. Measured 2026-11-30: with that
    arm removed the whole of `test_mcp_selfcheck.py` + `test_cli_context.py`
    passed (202 tests), i.e. the exit contract was UNPINNED — which is why this
    test exists and asserts BOTH arms, so it cannot be satisfied by "always 1".

    ⛔ AND THE VERDICT'S OWN INTEGER IS ENVIRONMENT-DEPENDENT, which a first
    version of this test got wrong: it pinned 3, and 3 is only what a box whose
    `python3` imports tortoise reports (`resolves-unprobed`). On a box where it
    does not, the same install reports `python-lacks-tortoise`/1 — so the arm
    asserted the SANDBOX, not the contract, and red on the very box it was
    written on. The two exit arms are therefore driven hermetically, and the
    end-to-end arm asserts only the property that holds everywhere: a refusal is
    never 0.
    """
    from types import SimpleNamespace

    from tortoise import __main__ as cli

    # ⛔ chdir to an EMPTY scratch dir: the write must land in `project` only
    # because `dir` was honoured, so a `dir` regression reds here instead of
    # passing on a cwd coincidence, and nothing can ever land in this checkout.
    scratch = tmp_path / "not-the-checkout"
    scratch.mkdir()
    monkeypatch.chdir(scratch)

    def _args(**over):
        # ⛔ A dict LITERAL, not `base = dict(…); base.update(over)`. The sweep
        # (`tools/sdk_privatise.py --check`) counts untyped `.update(` receivers as
        # residue and RATCHETS on the total; the mutable form added one in a test
        # file and reddened the required `surface-guard` job by exactly 1
        # (11,911 -> 11,912, measured at tests/test_mcp_selfcheck.py:3505).
        return SimpleNamespace(**{
            "harness": "pi", "dir": str(project), "url": None,
            "dry_run": False, "verify": False, "no_verify": True,
            "no_hooks": True, "no_instructions": True, "uninstall": False,
            "scope": "project", **over,
        })

    # ── THE TWO EXIT ARMS, TESTED HERMETICALLY. ⛔ NOT through a real classify:
    # the verdict's own integer depends on whether the box's `python3` imports
    # tortoise (measured: this sandbox yields `python-lacks-tortoise`/1, a venv box
    # yields `resolves-unprobed`/3), so pinning 3 asserted an ENVIRONMENT, not the
    # contract. The arm under test is `_cmd_onboard_harness`'s decision, so the
    # result it decides on is supplied directly.
    real_onboard = harness_onboard.onboard

    def _result(refusals=(), status=mcp_selfcheck.OK):
        r = harness_onboard.InstallResult(harness="pi")
        r.verdict = mcp_selfcheck.Verdict(status=status, detail="crafted")
        r.refusals.extend(refusals)
        return r

    # (a) no refusal → the VERDICT's own code, untouched (0 for OK).
    monkeypatch.setattr(harness_onboard, "onboard",
                        lambda *a, **k: _result())
    assert cli._cmd_onboard_harness(_args()) == 0, (
        "a clean install must report the verdict's own code, never a refusal")
    capsys.readouterr()

    # (b) no refusal, abstention → 3 is still REACHABLE, so the refusal arm below
    # cannot be satisfied by an implementation that always returns 1.
    monkeypatch.setattr(harness_onboard, "onboard",
                        lambda *a, **k: _result(status="resolves-unprobed"))
    assert cli._cmd_onboard_harness(_args()) == 3, (
        "an abstention must keep its own integer (3), not collapse into 1")
    capsys.readouterr()

    # (c) a refusal → 1, whatever the verdict says.
    monkeypatch.setattr(harness_onboard, "onboard",
                        lambda *a, **k: _result(["eager: the entry is `lazy`"]))
    assert cli._cmd_onboard_harness(_args()) == 1, (
        "an install that refused must exit NON-ZERO — a refusal that exits 0 is "
        "read as success by every unattended caller")
    capsys.readouterr()

    # ── AND END TO END, on the real path: the pre-fix shape (an entry that omits
    # `lazy`) over a lazy base is exactly the state every install used to land in.
    # ⛔ NOT `monkeypatch.undo()`: that would also undo the autouse `sandbox_home`
    # patch, and this arm would then read the OPERATOR'S real `~/.pi/agent/.mcp.json`
    # — a test whose answer depends on the developer's machine, which is the exact
    # class this rewrite removes. Restore only the one symbol.
    monkeypatch.setattr(harness_onboard, "onboard", real_onboard)
    _base_layer(sandbox_home, {"lazy": True})
    real = harness_onboard.bridge_entry
    monkeypatch.setattr(harness_onboard, "bridge_entry",
                        lambda **kw: {k: v for k, v in real(**kw).items()
                                      if k != "lazy"})
    rc = cli._cmd_onboard_harness(_args())
    out = capsys.readouterr().out
    assert "tier:" in out and "mcp_load" in out, (
        "the refusal must still be SAID on the install path - and labelled "
        "`tier:`, because its own sentence says the entry is LAZY: " + out[-400:])
    assert rc != 0, (
        "an install whose effective tier is lazy must exit NON-ZERO — a refusal "
        f"that exits 0 is read as success by every unattended caller; got rc={rc}")

    # ── and a DRY RUN of that same install rehearses the same verdict ────
    rc = cli._cmd_onboard_harness(_args(dry_run=True))
    capsys.readouterr()
    assert rc != 0, (
        "a dry run that predicts a refusal must not exit 0 — the caller decides "
        f"whether to run the real install on that integer; got rc={rc}")


def test_a_subdirectory_install_still_carries_the_tier_on_the_shared_file(tmp_path,
                                                                        sandbox_home):
    """⛔ THE PROJECT LAYER IS THE REPO ROOT, NOT THE CWD.

    `_config_path` resolves the project layer through `mcp_selfcheck.write_layer`,
    so `cd <repo>/tortoise && tortoise onboard --harness claude` writes
    `<repo>/.mcp.json`. Resolving pi's layer against `project_dir` instead made the
    carry match nothing for exactly that invocation: measured, the claude install
    wrote `lazy: None` and the pi tier went back to
    `('lazy', '~/.pi/agent/.mcp.json')` — #14897 restored from a subdirectory.
    """
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)          # a work tree ROOT
    sub = repo / "tortoise"
    sub.mkdir()
    _base_layer(sandbox_home, {"lazy": True, "idleTimeoutMs": 900000})

    harness_onboard.write_config("pi", repo)
    assert mcp_selfcheck.effective_tier("pi", project_dir=repo)[0] == (
        mcp_selfcheck.TIER_EAGER), "fixture check: the pi install lands eager"

    result = harness_onboard.write_config("claude", sub)   # FROM a subdirectory
    entry = json.loads((repo / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert entry.get("lazy") is False, (
        "a claude install from a subdirectory must resolve the SAME repo-root "
        "file pi reads and carry the tier: " + repr(entry))
    assert mcp_selfcheck.effective_tier("pi", project_dir=repo)[0] == (
        mcp_selfcheck.TIER_EAGER), "the pi tools must still be present at start"
    assert any("kept" in a for a in result.actions), result.actions


def test_a_project_scope_dry_run_predicts_eager_over_a_lazy_base(project, sandbox_home):
    """⛔ PRECEDENCE, NOT DIFFERENCE.

    The project layer is the HIGHEST-precedence one, so writing `lazy: false` there
    beats a base `lazy: true`. A first version of the dry-run guard compared the
    supplying layer with the written one for mere DIFFERENCE and refused here,
    while the real run immediately after landed eager — a dry run that contradicts
    the install it rehearses, on the exact state this PR exists to fix.
    """
    _base_layer(sandbox_home, {"lazy": True})
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3", "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}}}}),
        encoding="utf-8")                        # the pre-fix shape: no `lazy`

    dry = harness_onboard.write_config("pi", project, dry_run=True, scope="project")
    real = harness_onboard.write_config("pi", project, scope="project")
    assert not dry.refusals, (
        "a project-scope write OVERTAKES the base, so the dry run must not refuse: "
        + repr(dry.refusals))
    assert [a for a in dry.actions if "connected at SESSION START" in a], dry.actions
    assert not real.refusals, real.refusals
    assert mcp_selfcheck.effective_tier("pi", project_dir=project)[0] == (
        mcp_selfcheck.TIER_EAGER)


def test_a_refusal_does_not_swallow_the_abstention_exit(tmp_path, monkeypatch):
    """⛔ 3 IS NOT 1. The instructions arm appends a refusal for ANY non-OK verdict,
    so a bare `return 1 if result.refusals` made the documented "could not probe"
    integer UNREACHABLE on the real install path — measured: a `resolves-unprobed`
    install returned 1 while its verdict was 3, and a caller distinguishing "retry
    the probe" from "fix the config" read the wrong one.

    REDS ON REVERT: change `return result.verdict.exit_code or 1` back to `return 1`.
    """
    from types import SimpleNamespace

    from tortoise import __main__ as cli

    args = SimpleNamespace(harness="pi", dir=str(tmp_path), url=None, dry_run=False,
                           verify=False, no_verify=True, no_hooks=True,
                           no_instructions=True, uninstall=False, scope="project")

    for status, expected in ((mcp_selfcheck.OK, 1), ("resolves-unprobed", 3)):
        result = harness_onboard.InstallResult(harness="pi")
        result.verdict = mcp_selfcheck.Verdict(status=status, detail="crafted")
        result.refusals.append("eager: the entry is `lazy`")
        monkeypatch.setattr(harness_onboard, "onboard",
                            lambda *a, _r=result, **k: _r)
        rc = cli._cmd_onboard_harness(args)
        assert rc == expected, (
            f"a refusal must be non-zero (never 0) but must NOT collapse the "
            f"verdict's own {status!r} integer: expected {expected}, got {rc}")


def test_a_CLAUDE_FIRST_install_cannot_green_a_lazy_pi_landing(project, sandbox_home):
    """⛔ THE OTHER HALF OF THE SHARED-FILE HAZARD — no prior install to carry from.

    `pi` and `claude`/`claude-code` declare the same project `.mcp.json`. The carry
    covers the case where a *pi* install already wrote the tier fields; on a FIRST
    `claude` install there is nothing to carry, so an entry with no tier field
    lands in the file `pi` reads, inherits `lazy: true` from the machine base, and
    the install reported success. Measured before this pin:
    `write_config("claude", <repo>/tortoise)` → `refusals: []`, `actions: []`,
    pi tier `('lazy', '~/.pi/agent/.mcp.json')` — the #14897 defect through a
    supported command.

    REDS ON REVERT: restore the early `if canonical_harness(harness) not in
    TIERED_HARNESSES: return` in `_report_tier` (the verdict then says nothing for
    a file `pi` reads, and the refusal list is empty).
    """
    _base_layer(sandbox_home, {"lazy": True, "idleTimeoutMs": 900000})
    result = harness_onboard.write_config("claude", project)

    # ⛔ REPORTED, NOT REFUSED. This sentence is about `pi`, on a `claude` install,
    # and a refusal now carries a non-zero exit — so it must not fail the install
    # the user actually asked for. It must still be SAID: greening it is the defect.
    said = [r for r in result.actions + result.refusals
            if r.startswith(("eager", "tier"))]
    assert said, (
        "a FIRST `claude` install has nothing to carry, so the entry it writes "
        "into the file `pi` reads inherits `lazy: true` from the base — that must "
        "be SAID, not greened: " + repr((result.actions, result.refusals)))
    assert not result.refusals, (
        "another harness's machine config must not refuse the harness the user "
        "installed — that is a non-zero exit for a claude bootstrap: "
        + repr(result.refusals))
    assert "mcp_load" in said[0], said[0]
    assert "`pi`" in said[0], (
        "the message is about ANOTHER harness's reader, so it must name it — a bare "
        "\"not present at session start\" asserts a consequence for the harness "
        "the user just installed, whose tier nobody knows: " + said[0])
    assert str(sandbox_home / ".pi/agent/.mcp.json") in said[0], (
        "the message must name the LAYER that supplied `lazy`, or the reader "
        "edits the file that is already correct: " + said[0])
    # ⛔ …and the fix REPORTS, it does not invent: `claude` has no lifecycle tier,
    # so the field must not appear in claude's own config as a side effect.
    entry = json.loads((project / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert "lazy" not in entry, (
        "reporting the pi tier must not write a `lazy` field into a non-tiered "
        f"harness's entry: {entry!r}")


def test_the_eager_ACTION_only_claims_the_field_the_entry_actually_carries(project,
                                                                    sandbox_home):
    """⛔ A GREEN THAT DESCRIBES A KEY THE FILE DOES NOT HAVE.

    A non-tiered install reports a TIERED reader's tier, and on a first such
    install the entry it wrote carries NO `lazy`. The action claimed
    "`\"lazy\": false` on the entry" there — measured: `claude` install, no base →
    the written entry had no `lazy` key while the line said it did, promising
    exactly the immunity the file lacks (a base declaring `lazy: true` re-lazifies
    it, which is why the same command then refuses).
    """
    result = harness_onboard.write_config("claude", project)
    entry = json.loads((project / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    said = " ".join(a for a in result.actions if "SESSION START" in a)
    assert said, result.actions
    assert "lazy" not in entry, (
        "fixture check: a claude entry carries no tier field")
    assert "`\"lazy\": false` on the entry" not in said, (
        "the action must not claim a field the entry does not carry: " + said)
    assert "NO layer declares" in said and "WILL re-lazify" in said, said


def test_a_SUBDIRECTORY_dry_run_predicts_the_refusal_before_the_file_exists(tmp_path,
                                                                          sandbox_home):
    """⛔ THE REHEARSAL MUST NOT STAY SILENT WHERE THE INSTALL REFUSES.

    `_layer_path` fell back to `project_dir` while the writer falls back to the git
    top-level, so from a subdirectory with NO project file yet, `_tiered_readers_of`
    answered `[]` and the dry run emitted nothing — measured: dry `refusals: []`,
    real run `inherited from ~/.pi/agent/.mcp.json`. REDS ON REVERT: restore the
    `project_dir` fallback in `_layer_path`.

    ⛔ THE BASE CARRIES A TRANSPORT ON PURPOSE. A base declaring ONLY `lazy` is an
    entry the loader cannot start, so `read_entry` classes it `entry-absent` and
    the tier is deliberately NOT claimed from it (see `_report_tier`) — a lazy
    field on an entry that is discarded is not a fact about the entry the harness
    runs. The regression this pin exists for needs a LOADABLE lazy base.
    """
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "tortoise"
    sub.mkdir()
    _base_layer(sandbox_home, {
        "lazy": True, "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}})

    dry = harness_onboard.write_config("claude", sub, dry_run=True)
    told = [a for a in dry.actions if "SESSION START" in a or "mcp_load" in a]
    assert told, (
        "the dry run must predict what the install will say about the tier, not "
        "stay silent where the real run speaks: " + repr(dry.actions))
    real = harness_onboard.write_config("claude", sub)
    assert dry.refusals == real.refusals, (
        f"dry={dry.refusals!r} real={real.refusals!r}")
    assert ([a.replace(" (planned)", "") for a in dry.actions]
            == [a.replace(" (planned)", "") for a in real.actions]), (
        f"dry={dry.actions!r} real={real.actions!r}")


def test_a_DOWN_verdict_never_prints_the_mcp_load_remedy(project, sandbox_home,
                                                        monkeypatch):
    """⛔ THE TIER CLAUSE NAMES A REMEDY THAT REQUIRES THE ENTRY TO START.

    `mcp_load tortoise` cannot help an entry whose command does not exist, so
    appending the clause to a DOWN line promises the one thing that cannot work —
    next to the fix that can. Measured on a missing interpreter over a lazy base:
    `DOWN [command-missing] … the command does not exist on this machine — ⚠️ this
    entry is `lazy` … they appear only after `mcp_load tortoise``. The tier is still
    on the verdict (and in `--json`): only the promise is gated.

    REDS ON REVERT: drop the `and self.status in (OK, RESOLVES_UNPROBED)` guard in
    `Verdict.line()`.
    """
    _base_layer(sandbox_home, {"lazy": True})
    _write_config(project, {
        "type": "stdio", "command": "/nonexistent/14897/python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}})

    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.COMMAND_MISSING, verdict.line()
    assert verdict.tier == mcp_selfcheck.TIER_LAZY, (
        "the tier is a separate fact and must stay on the verdict: "
        + repr(verdict.tier))
    assert "mcp_load" not in verdict.line(), (
        "a DOWN line must not prescribe the load call that its own first clause "
        f"says cannot succeed: {verdict.line()!r}")


def test_a_DROPPED_entry_is_not_given_a_tier_from_the_layer_that_was_dropped(
        project, sandbox_home):
    """⛔ A BASE THE LOADER DISCARDS CONTRIBUTES NOTHING — INCLUDING `lazy`.

    `read_entry` hands the dropped entry back so the class can name the fault, and
    `_report_tier` then called `effective_tier` DIRECTLY — bypassing the
    `entry-absent` guard `_with_tier` applies — so it reported "the effective entry
    is `lazy` (inherited from <that file>)" and told the operator to add `lazy:
    false` there, which cannot fix a drop caused by a non-string transport. The dry
    run REFUSED (exit 1) where the real run landed eager (exit 3).

    REDS ON REVERT: delete the `ENTRY_ABSENT` early return in `_report_tier`.
    """
    _write_config(project, {"lazy": True, "url": ["https://a/mcp", "https://b/mcp"]})

    dry = harness_onboard.write_config("pi", project, dry_run=True, scope="user")
    assert not dry.refusals, (
        "a lazy field on a DISCARDED entry is not a fact about the entry the "
        "harness runs — refusing here fails an install that succeeds: "
        + repr(dry.refusals))
    real = harness_onboard.write_config("pi", project, scope="user")
    assert not real.refusals, real.refusals


def test_a_CARRIED_lazy_true_makes_the_dry_run_predict_LAZY(project, sandbox_home):
    """⛔ THE REHEARSAL MUST MODEL THE ENTRY IT IS ABOUT TO WRITE, IN BOTH DIRECTIONS.

    `_carry_tier_fields` copies the existing shared entry's tier onto the entry being
    written. The dry-run precedence test only knew the OTHER direction ("pre-write
    merge is lazy, entry declares false → flip to eager"), so a pre-write merge that
    read EAGER — because its surviving entry is one the loader IGNORES — became a
    post-write LAZY (the carried `true` now sits in a loadable entry) and nothing
    flipped it back. Measured: the rehearsal printed "connected at SESSION START
    (planned)" for an install that landed lazy — 2 of 264 cells inverted, 8 more
    dropped the lazy sentence the real run prints.

    REDS ON REVERT: delete the `pending is True` arm of the dry-run precedence test.
    """
    _base_layer(sandbox_home, {
        "lazy": False, "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}})
    # An AMBIGUOUS existing entry: declares both transports AND `lazy: true`.
    _write_config(project, {
        "type": "http", "url": "https://api.premiselabs.co/mcp/", "lazy": True})

    dry = harness_onboard.write_config("claude", project, dry_run=True)
    tier_said = " ".join(a for a in dry.actions
                         if a.startswith(("eager:", "tier:")))
    assert tier_said, dry.actions
    assert "NOT present at session start" in tier_said, (
        "the carried `lazy: true` IS the landing, so the rehearsal must predict "
        f"lazy rather than a session-start connection: {tier_said!r}")
    assert not any("connected at SESSION START" in a.replace("NOT present", "")
                   for a in dry.actions), dry.actions

    real = harness_onboard.write_config("claude", project)
    assert ([a.replace(" (planned)", "") for a in dry.actions
             if a.startswith(("eager:", "tier:"))]
            == [a for a in real.actions
                if a.startswith(("eager:", "tier:"))]), (
        f"dry={dry.actions!r} real={real.actions!r}")
    assert mcp_selfcheck.effective_tier("pi", project_dir=project)[0] == (
        mcp_selfcheck.TIER_LAZY)


def test_the_carry_keeps_timeoutMs_even_when_the_entry_declares_no_lazy(project,
                                                                       sandbox_home):
    """⛔ THE CONNECT BUDGET IS HALF THE FIX, AND IT WAS DROPPED ON ITS OWN.

    `_carry_tier_fields` returned early unless the existing entry declared `lazy`,
    so an entry carrying `timeoutMs` WITHOUT it — the shape `read_entry` names as the
    extension's own recovery hint ("set ONLY `timeoutMs` in `.mcp.json`") — lost the
    budget, and an eager entry then ran on pi's 15 s default: the exact failure
    `EAGER_TIMEOUT_MS` exists to prevent (the hosted endpoint is cold for 15-35 s).

    REDS ON REVERT: gate the carry on `TIER_FIELD not in existing` again.
    """
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "timeoutMs": harness_onboard.EAGER_TIMEOUT_MS})
    result = harness_onboard.write_config("claude", project)
    entry = json.loads((project / ".mcp.json").read_text())["mcpServers"]["tortoise"]
    assert entry.get("timeoutMs") == harness_onboard.EAGER_TIMEOUT_MS, (
        "the carried connect budget must survive an entry that declares no `lazy`: "
        + repr(entry))
    said = " ".join(a for a in result.actions if a.startswith("tier: kept"))
    assert said, result.actions
    # ⛔ AND IT MUST NOT CLAIM A TIER IT DID NOT CARRY. The `timeoutMs`-only shape is
    # `mcp-client`'s own documented recovery ("raise `timeoutMs` … set only that
    # field"), and reading `entry.get("lazy")` unconditionally made the message
    # report `lazy: null` as a kept value and promise "no machine-level base can
    # override it" — while the entry set no `lazy` at all and the next line of the
    # same command said a base declaring `lazy: true` WOULD re-lazify it.
    assert "lazy" not in entry, "fixture check: no tier field is carried here"
    assert "override" not in said and "which IS lazy" not in said, (
        "a timeoutMs-only carry must not announce a tier: " + said)
    assert "NO tier field was carried" in said, said
    # ⛔ AND THE REMEDY MUST BE ONE THAT CAN DO IT. This install is `claude`, whose
    # entry carries no `lazy` field at all (`bridge_entry` writes it for
    # `TIERED_HARNESSES` only), so "re-run `--harness claude` to pin it" prescribes a
    # command that provably cannot pin a tier — the same "remedy that does not work
    # where it is printed" class this branch has already fixed three times. The
    # harness that CAN pin it is the tiered READER of this file.
    assert "--harness pi" in said, (
        "the remedy must name the tiered reader that can write the field, not the "
        "installing harness: " + said)
    assert "--harness claude" not in said, said


def test_a_dry_run_CARRY_is_marked_planned(project, sandbox_home):
    """⛔ --dry-run WRITES NOTHING, so "kept" must not be a past-tense claim.

    Every sibling planned message in `harness_onboard` says "(planned)"; the carry
    said "kept `lazy` …" identically on both paths, so a rehearsal reported an
    accomplished action it had not performed — the false-statement class this file's
    own comment condemns for the whole-document re-write message.

    REDS ON REVERT: drop the `dry_run` argument from `_carry_tier_fields`.
    """
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True})
    dry = harness_onboard.write_config("claude", project, dry_run=True)
    kept = [a for a in dry.actions if a.startswith("tier: kept")]
    assert kept, dry.actions
    assert all(a.endswith("(planned)") for a in kept), (
        "a dry run must not claim it already kept the field: " + repr(kept))
    real = harness_onboard.write_config("claude", project)
    assert all(not a.endswith("(planned)") for a in real.actions
               if a.startswith("tier: kept")), real.actions


def test_a_MACHINE_layer_is_called_inherited_and_the_entry_is_not(project, sandbox_home):
    """⛔ WHO DECLARED IT IS DECIDED BY LAYER KIND, NOT BY PATH EQUALITY.

    "declared vs inherited" used to be decided by comparing the supplying layer with
    the file the TRANSPORT came from (the verifier) or the write target (the
    installer) — neither of which is "the file that carries the entry". Whenever they
    differ, a field the entry itself declares was announced as inherited. Measured: a
    project `.mcp.json` declaring `lazy: true` under a base that supplies the
    transport → "(inherited from <proj>/.mcp.json)".

    REDS ON REVERT: make `tier_origin` return the "declared on the entry" phrase for
    a `~`-relative machine layer (or compare `tier_source` to the transport's file).
    """
    base = _base_layer(sandbox_home, {
        "lazy": True, "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}})
    # (a) the MACHINE layer supplies the field → inherited
    inherited = mcp_selfcheck.classify("pi", project_dir=project)
    assert inherited.tier == mcp_selfcheck.TIER_LAZY, inherited.line()
    assert "inherited from" in inherited.line(), inherited.line()
    assert str(base) in inherited.line(), inherited.line()

    # (b) the ENTRY declares it while the BASE supplies the transport → declared
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True})
    declared = mcp_selfcheck.classify("pi", project_dir=project)
    assert declared.tier == mcp_selfcheck.TIER_LAZY, declared.line()
    assert "inherited" not in declared.line(), (
        "the entry's own file is the only declarer, so nothing was inherited: "
        + declared.line())
    assert "declared on the entry" in declared.line(), declared.line()

    reported = harness_onboard.write_config("claude", project)
    said = " ".join(a for a in reported.actions
                    if a.startswith(("eager:", "tier:")))
    assert said, reported.actions
    assert "inherited" not in said, (
        "the installer and the verifier must not disagree about the same file: "
        + said)


def test_the_carry_reports_the_tier_the_kept_VALUE_actually_produces(project,
                                                                    sandbox_home):
    """⛔ THE LOADER'S QUESTION IS `cfg.lazy === true`, NOT `is False`.

    The carry gate was `value is False`, so `1`, `"true"`, `0`, `"false"` and
    `null` were all announced as "NOT eager … stay behind `mcp_load`" while
    `effective_tier` reported the same file EAGER in the next line. Measured:
    existing entry `lazy: 1`, `write_config("claude", …)` printed both sentences.

    REDS ON REVERT: the sibling
    `test_the_carry_says_a_kept_lazy_true_is_STILL_lazy` reds when the message is
    gated on `value is False` again; THIS pin's discriminator is the immunity claim,
    so it reds if that sentence is reverted to "not immune to a base" (measured: the
    `value is False` mutant leaves it green, because every value it iterates already
    lands in the same branch).
    """
    for value in (1, "true", 0, "false", None):
        _write_config(project, {
            "type": "stdio", "command": "python3",
            "args": ["-m", "tortoise.mcp_bridge"],
            "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
            "lazy": value})
        result = harness_onboard.write_config("claude", project)
        kept = " ".join(a for a in result.actions if a.startswith("tier: kept"))
        assert kept, (value, result.actions)
        assert "stay behind `mcp_load`" not in kept, (
            f"the loader reads `lazy: {value!r}` as EAGER (`cfg.lazy === true`), so "
            f"the carry must not call it lazy: {kept!r}")
        # ⛔ ASSERT THE STATE, NOT THE PHRASE. The old assertion looked for
        # "re-lazify"/"pins it", i.e. it pinned WORDING — so it passed over a false
        # claim (the entry now SETS the field, so no base can override it) and would
        # have blocked the correction. What must hold is that the sentence agrees
        # with what the install actually produced.
        tier, source = mcp_selfcheck.effective_tier("pi", project_dir=project)
        assert tier == mcp_selfcheck.TIER_EAGER, (value, tier, source)
        assert Path(source).resolve() == (project / ".mcp.json").resolve(), (
            f"the carried value is SET on the entry, so it is the layer that "
            f"decided: {value!r} → {source!r}")
        assert "cannot override it" in kept or "no machine-level base" in kept, (
            "the sentence must state the immunity the carry actually provides: "
            + kept)
        assert "not immune" not in kept, kept


def test_a_tier_declared_on_the_entry_is_not_called_INHERITED(project,
                                                             sandbox_home):
    """⛔ "INHERITED FROM X" IS FALSE WHEN X IS THE ENTRY'S OWN FILE.

    `tier_source` is the layer that SUPPLIED the field — for a field the entry's own
    file declares, that same file, and nothing was inherited. Measured: a project
    entry declaring `lazy: true` with NO base at all → "inherited from
    <proj>/.mcp.json", about the file the reader is looking at.

    REDS ON REVERT: restore the unconditional `inherited from {tier_source}`.
    """
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True})

    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.tier == mcp_selfcheck.TIER_LAZY, verdict.line()
    assert "inherited" not in verdict.line(), (
        "the entry's own file supplied the field, so nothing was inherited: "
        + repr(verdict.line()))
    assert "declared on the entry" in verdict.line(), verdict.line()

    reported = harness_onboard.write_config("claude", project)
    said = " ".join(a for a in reported.actions if "SESSION START" in a or "lazy" in a)
    assert "inherited from" not in said, said


def test_the_LIVE_verdict_does_not_re_attribute_the_tier_it_carried(project,
                                                                   monkeypatch):
    """⛔ `mcp-status` IS LIVE BY DEFAULT, SO THE TIER MUST SURVIVE THE PROBE.

    `check()` rebuilds the verdict on three refusal arms and again around the probe,
    and it copied `tier` + `tier_source` but NOT `tier_origin` — so `tier_note()` fell
    back to `inherited from {tier_source}` and the flagship command (live is the
    default: `live=not args.offline`) attributed a field the ENTRY declares to that
    same entry's own file, while `--offline` said "declared on the entry". Measured:
    project `.mcp.json` declaring `lazy: true` with no base → default `mcp-status`
    printed "(inherited from <proj>/.mcp.json)", `--offline` printed "(declared on
    the entry in <proj>/.mcp.json)". The tier was right on both; the parenthetical
    is a claim about WHO declared it.

    REDS ON REVERT: drop the `tier_origin` carry from EITHER arm this test exercises
    — the local-stdio early return, or the post-probe verdict. `check()`'s other two
    refusal arms are NOT pinned here and cannot be with a lazy tier: the configs that
    reach them are short-circuited by `check()`'s own
    `static.status not in (OK, RESOLVES_UNPROBED)` guard first (measured: an `http`
    entry with no readable endpoint classifies `command-missing`; an entry whose
    header interpolates an unset variable classifies `env-unset`), so no lazy-tier
    config survives to them.
    """
    # Two entry shapes, so BOTH reachable carries are pinned: the bridge entry is the
    # arm the post-probe carry renders on a working install, and the local stdio
    # server returns at the `not _forwards_over_http` refusal before any probe.
    for entry in (
            {"type": "stdio", "command": "python3",
             "args": ["-m", "tortoise.mcp_bridge"],
             "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
             "lazy": True},
            {"type": "stdio", "command": "python3",
             "args": ["-m", "http.server"],
             "lazy": True}):
        _write_config(project, entry)
        monkeypatch.setattr(mcp_selfcheck, "probe", lambda **kw: mcp_selfcheck.Verdict(
            status=mcp_selfcheck.OK, detail="live call succeeded"))

        offline = mcp_selfcheck.classify("pi", project_dir=project)
        live = mcp_selfcheck.check("pi", project_dir=project, live=True)
        assert live.tier == mcp_selfcheck.TIER_LAZY, (entry, live.line())
        assert "inherited" not in live.line(), (
            "the entry's own file is the only declarer, on the live path too: "
            + live.line())
        assert "declared on the entry" in live.line(), (entry, live.line())
        assert live.tier_origin == offline.tier_origin, (
            f"the offline and live paths must describe the SAME layer: "
            f"{offline.tier_origin!r} vs {live.tier_origin!r}")


def test_a_dry_run_does_not_deny_the_tier_the_entry_itself_CARRIES(project,
                                                                   sandbox_home):
    """⛔ A REHEARSAL AND ITS REAL RUN MUST NOT CONTRADICT EACH OTHER.

    The dry-run arm clears `source` when the pending write WINS the field, so a
    carried value that is not literally `true` (`effective_tier` calls `1`, `"true"`,
    `0`, `"false"`, `null` EAGER, because the loader tests `cfg.lazy === true`) fell
    through to the `source == ""` sentence, which said NO layer declares `lazy` and
    that a machine base WILL re-lazify the entry — two lines below the `tier: kept`
    line naming that value. Measured: entry `lazy: 1`, base `lazy: true`,
    `write_config("claude", …, dry_run=True)`; the real run of the same config said
    "because \u2026 declares `lazy: 1`".

    REDS ON REVERT: report the `source == ""` arm without consulting the entry's own
    declared value.
    """
    result = _base_layer(sandbox_home, {"lazy": True})
    assert result.exists()
    for value in (1, "true", 0, "false", None):
        _write_config(project, {
            "type": "stdio", "command": "python3",
            "args": ["-m", "tortoise.mcp_bridge"],
            "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
            "lazy": value})
        dry = harness_onboard.write_config("claude", project, dry_run=True)
        said = " ".join(a for a in dry.actions
                        if a.startswith(("eager:", "tier:")))
        assert said, (value, dry.actions)
        assert "NO layer declares" not in said, (
            f"the entry SETS `lazy: {value!r}`, so something declares it: {said!r}")
        assert f"lazy: {json.dumps(value)}" in said, (
            f"the sentence must name the value the entry carries ({value!r}): "
            f"{said!r}")
        assert "re-lazify" not in said, (
            "a field the entry SETS is not re-lazified by a base: " + said)
        real = harness_onboard.write_config("claude", project)
        assert ([a.replace(" (planned)", "") for a in dry.actions
                 if a.startswith(("eager:", "tier:"))]
                == [a for a in real.actions
                    if a.startswith(("eager:", "tier:"))]), (
            f"dry={value!r} {dry.actions!r}\nreal={real.actions!r}")


def test_a_no_git_ancestor_layer_is_ranked_the_way_it_was_READ(tmp_path,
                                                             sandbox_home):
    """⛔ THE DRY RUN MUST NOT REFUSE AN INSTALL IT WILL SHADOW — AND SUCCEED.

    `_layer_rank` ranks the WRITE target; `read_entry` ranks the file it READ. With
    no git work tree these are different resolutions of the SAME layer — the read
    walk finds `<ancestor>/.mcp.json`, `write_layer` names the not-yet-existing
    `<project_dir>/.mcp.json` — so the supplying layer ranked `None`, the guard kept
    the refusal, and the dry run printed "set `lazy`: false on <ancestor>" while the
    real run wrote `<project_dir>/.mcp.json`, which SHADOWS the ancestor, and landed
    eager. Measured: 9 of 288 matrix cells; every one no-git + ancestor + project
    scope.

    REDS ON REVERT: rank `their_rank` through `_layer_rank` instead of
    `_layer_index_of`, or drop the `our_rank <= their_rank` flip.
    """
    ancestor = tmp_path / "anc"
    work = ancestor / "work"
    work.mkdir(parents=True)
    (ancestor / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True}}}), encoding="utf-8")
    _base_layer(sandbox_home, {"lazy": True})
    # ⛔ ASSERT THE PRECONDITION. This pin is about life OUTSIDE a git work tree, and
    # `tmp_path` landing inside one (`--basetemp=./.tmp`) would silently change what
    # it measures: `_repo_root` would find the checkout, `write_layer` would return
    # the ancestor file instead of the not-yet-existing project one.
    assert mcp_selfcheck._repo_root(work) is None, (
        "this pin must run outside a git work tree: " + str(work))

    dry = harness_onboard.write_config("pi", work, dry_run=True)
    assert not dry.refusals, (
        "the project-scope write SHADOWS the ancestor layer, so the install lands "
        "eager — refusing here fails an install that succeeds: " + repr(dry.refusals))
    real = harness_onboard.write_config("pi", work)
    assert real.refusals == dry.refusals, (dry.refusals, real.refusals)
    assert ([a.replace(" (planned)", "") for a in dry.actions]
            == [a.replace(" (planned)", "") for a in real.actions]), (
        f"dry={dry.actions!r} real={real.actions!r}")
    assert any("SESSION START" in a for a in dry.actions), dry.actions
    assert mcp_selfcheck.effective_tier("pi", project_dir=work)[0] == (
        mcp_selfcheck.TIER_EAGER)


def test_a_DISCARDED_entry_reports_NO_tier_on_the_verifier_surface(project,
                                                                  sandbox_home):
    """⛔ THE GUARD `_with_tier` WRITES IN ITS OWN COMMENT COULD NEVER FIRE.

    `_classify` RENAMES an `entry-absent` miss to the fault class it can name, so a
    DROPPED entry (a non-string transport) comes back as `command-missing` and the
    `verdict.status in (ENTRY_ABSENT, …)` guard never matches — `mcp-status --json`
    reported `tier: lazy` and a `tier_source` for a config the harness never loads,
    while the installer refused to.

    REDS ON REVERT: delete the `read_entry` status check in `_with_tier`.
    """
    _base_layer(sandbox_home, {"lazy": True,
                               "url": ["https://a/mcp", "https://b/mcp"]})

    merged = mcp_selfcheck.read_entry("pi", project_dir=project)
    assert merged[3] == mcp_selfcheck.ENTRY_ABSENT, (
        "fixture check: this entry is DROPPED by the loader: " + repr(merged[3]))
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status != mcp_selfcheck.ENTRY_ABSENT, (
        "fixture check: the class was renamed to the fault it can name: "
        + verdict.status)
    assert verdict.tier == mcp_selfcheck.TIER_NONE, (
        "a tier read out of a layer the merge DISCARDED is not a fact about the "
        f"entry the harness runs: {verdict.tier!r} ({verdict.tier_source!r})")
    assert verdict.tier_source == "", repr(verdict.tier_source)


def test_an_inherited_tier_names_the_layer_that_SUPPLIED_it(project, sandbox_home):
    """⛔ `tier_source` MUST NAME THE SUPPLYING LAYER, INCLUDING ON THE DROPPED-BASE ARM.

    `read_entry` hands a DROPPED entry back with its own `_origin` map; without it,
    an INHERITED tier read as "declared on the entry" — the misattribution this
    module exists to remove, pointing at the file that is already correct.

    REDS ON REVERT: delete `attributed["_origin"] = …` from the dropped-base arm of
    `read_entry`.
    """
    del project
    _base_layer(sandbox_home, {"lazy": True,
                               "type": "stdio", "command": "python3",
                               "args": ["-m", "tortoise.mcp_bridge"],
                               "env": {"TORTOISE_MCP_URL": "https://x/mcp/"}})
    _dropped = sandbox_home / "dropped"
    _dropped.mkdir(exist_ok=True)
    # ⛔ BOUND THE PROJECT WALK: `sandbox_home` lives under pytest's `tmp_path`, and
    # an ancestor `.mcp.json` above `/tmp` would supply the project layer instead of
    # the base this pin is about (measured: this box has one).
    (_dropped / ".git").mkdir(exist_ok=True)
    (sandbox_home / ".pi/agent/.mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "lazy": True, "url": ["https://a/mcp", "https://b/mcp"]}}}),
        encoding="utf-8")

    tier, source = mcp_selfcheck.effective_tier("pi", project_dir=_dropped)
    assert tier == mcp_selfcheck.TIER_LAZY, (tier, source)
    assert source == str(sandbox_home / ".pi/agent/.mcp.json"), (
        "the dropped base SUPPLIED `lazy`, so `tier_source` must name it rather "
        f"than presenting it as declared on the entry: {source!r}")


def test_the_eager_action_names_the_LAYER_when_one_declares_the_field(project,
                                                                     sandbox_home):
    """⛔ "NO LAYER DECLARES `lazy`" IS FALSE WHEN THE BASE SETS IT.

    The non-tiered arm reports a TIERED reader's tier, and its message is built from
    the ENTRY's keys. With a base that explicitly declares `"lazy": false` the entry
    still carries no tier, so the action said nothing declared it — about a file that
    does, and it hid the layer that actually pins the tier. Measured: base
    `lazy: false` → action "because NO layer declares `lazy`".
    """
    _base_layer(sandbox_home, {"lazy": False})
    result = harness_onboard.write_config("claude", project)
    said = " ".join(a for a in result.actions if "SESSION START" in a)
    assert said, result.actions
    assert "NO layer declares" not in said, said
    assert str(sandbox_home / ".pi/agent/.mcp.json") in said, (
        "the action must NAME the layer that declares the field: " + said)
    assert "lazy: false" in said, said


def test_the_eager_action_renders_the_value_the_layer_actually_declares(project,
                                                                      sandbox_home):
    """⛔ THE ACTION HARD-CODED `lazy: false` ABOUT A FILE THAT SAID SOMETHING ELSE.

    `effective_tier` compares with `is True` — the loader's own `cfg.lazy === true`
    — so `1` and `"true"` read EAGER, and the eager action then announced that the
    layer "declares `lazy: false`". Measured: base `{"lazy": 1}` → exactly that
    sentence, about a file holding `1`.

    REDS ON REVERT: restore the literal `declares \u0060lazy: false\u0060` in the
    `if source:` arm of `_report_tier`.
    """
    _base_layer(sandbox_home, {"lazy": 1})
    result = harness_onboard.write_config("claude", project)
    said = " ".join(a for a in result.actions if "SESSION START" in a)
    assert said, result.actions
    assert "`lazy: 1`" in said, (
        "the action must render the value the layer declares, not a boolean it "
        "assumed: " + said)
    assert "lazy: false`" not in said, said


def test_the_carry_says_a_kept_lazy_true_is_STILL_lazy(project, sandbox_home):
    """⛔ THE CARRY ARGUED FOR THE VALUE IT KEPT, WHICHEVER IT WAS.

    `_carry_tier_fields` keeps whatever the existing entry declares — including
    `lazy: true` — and then said "dropping the field would put the `tortoise_*`
    tools back behind `mcp_load`", which is backwards: they are already behind it,
    and dropping the field is what makes the reader eager. The same command then
    reports the tools are NOT present at session start. Measured: repo entry
    `lazy: true`, `write_config("claude", …)` printed both sentences.

    REDS ON REVERT: drop the `is False` gate on the carry message.
    """
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True})
    result = harness_onboard.write_config("claude", project)
    kept = " ".join(a for a in result.actions if a.startswith("tier: kept"))
    assert kept, result.actions
    assert "back behind `mcp_load`" not in kept, (
        "the carry must not claim it rescued the tools from the state it just "
        f"preserved: {kept!r}")
    assert "stay behind `mcp_load`" in kept, kept
    assert "`lazy: true`" in kept, kept


def test_a_pi_dry_run_never_advises_the_re_run_that_refuses_identically(project,
                                                                      sandbox_home):
    """⛔ THE REMEDY MUST WORK WHERE IT IS PRINTED — AND DID NOT.

    The tiered dry-run arm printed `Fix: re-run without --dry-run`, but that arm is
    only reachable when the write does NOT win the field (the precedence test flips
    the tier to EAGER exactly when it does) — so the command it recommends is the
    one that reproduces the identical refusal. Measured over base ∈ {none, true,
    false} × repo entry ∈ {absent, lazy:true, no-lazy} × scope ∈ {project, user}:
    all 3 reachable pi dry-run refusals advised the re-run, and all 3 refused
    identically when re-run.

    REDS ON REVERT: restore the `dry_run and tiered == canonical_harness(harness)`
    arm on `remedy`.
    """
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True})
    dry = harness_onboard.write_config("pi", project, dry_run=True, scope="user")
    assert dry.refusals, ("fixture check: this shape must refuse: "
                          + repr(dry))
    for said in dry.refusals:
        assert "re-run without" not in said, (
            "the dry run must not advise the one command whose whole job is to "
            f"reproduce this refusal: {said!r}")
        assert '`"lazy": false` on ' in said, (
            "the remedy must name the LAYER to edit: " + said)
    real = harness_onboard.write_config("pi", project, scope="user")
    assert real.refusals == dry.refusals, (
        f"dry={dry.refusals!r} real={real.refusals!r}")


def test_an_unresolvable_layer_rank_is_not_a_prediction_of_eager(tmp_path,
                                                                sandbox_home):
    """⛔ A DRY RUN THAT CANNOT PROVE ITS WRITE WINS MUST NOT PREDICT A LANDING.

    `_layer_rank` is bounded to the repo root while `read_entry` walks up to the
    filesystem root, so outside a git work tree the layer that supplies `lazy` can
    rank `None` — and `theirs is None` used to fall through to EAGER. Measured: no
    git anywhere, an ancestor `.mcp.json` declaring `lazy: true`, `--scope user`
    from `<anc>/work` → `DRY refusals: []` and "eager (planned)", `REAL refusals:
    ['… inherited from <anc>/.mcp.json']`.

    REDS ON REVERT: it takes BOTH halves — rank `their_rank` through `_layer_rank`
    instead of `_layer_index_of` AND drop the `their_rank is not None` guard in the
    same step. Measured: the ranking change ALONE leaves this pin GREEN (it reds
    `test_a_no_git_ancestor_layer_is_ranked_the_way_it_was_READ` instead — the two
    tests pin the two faces of one pair), and the guard alone stays green as well. So
    this pin guards the PAIR, not one line, and a `REDS ON REVERT` naming either half
    by itself would be a claim this test does not support.
    """
    ancestor = tmp_path / "anc"
    work = ancestor / "work"
    work.mkdir(parents=True)
    (ancestor / ".mcp.json").write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        "lazy": True}}}), encoding="utf-8")
    _base_layer(sandbox_home, {"lazy": True})
    assert mcp_selfcheck._repo_root(work) is None, (
        "this pin is about life outside a git work tree: " + str(work))

    dry = harness_onboard.write_config("pi", work, dry_run=True, scope="user")
    real = harness_onboard.write_config("pi", work, scope="user")
    assert real.refusals, "fixture check: the real run must refuse here"
    assert dry.refusals == real.refusals, (
        f"dry={dry.refusals!r} real={real.refusals!r}")


def test_the_live_green_carries_the_tier_the_probe_cannot_see(project, sandbox_home,
                                                             monkeypatch):
    """⛔ THE TWO LINES THAT CLOSE #14897 HAD NO PIN AT ALL.

    `probe()` grades the ENDPOINT and reads no harness file, so `26 tools
    registered` was true while the entry sat behind a manual `mcp_load`. The fix is
    the carry in `check()` — and deleting it left every test green: the tier tests
    all go through `classify()`, and `mcp-status --json` monkeypatches `check`
    itself, so nothing reached the probe.

    REDS ON REVERT: delete `probed.tier = static.tier` (or the `tier_source` line)
    from `check`.
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-14897")
    _base_layer(sandbox_home, {"lazy": True})
    _write_config(project, {
        "type": "stdio", "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}})
    monkeypatch.setattr(mcp_selfcheck, "probe", lambda **kw: mcp_selfcheck.Verdict(
        status=mcp_selfcheck.OK, detail="26 tools registered"))

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.OK, verdict.line()
    assert verdict.tier == mcp_selfcheck.TIER_LAZY, verdict.line()
    assert "mcp_load" in verdict.line(), (
        "a green that cannot say the tools are absent until `mcp_load` IS the "
        f"#14897 false promise: {verdict.line()!r}")
    assert str(sandbox_home / ".pi/agent/.mcp.json") in verdict.line(), verdict.line()


# ── #17674 · distribution-unique bridge console script + PyPI tortoise diagnosis ──


def _make_fake_py39_with_orm_collision(tmp_path: Path) -> Path:
    """A fake `python3` mimicking macOS CLT Python 3.9 with PyPI `tortoise` ORM.

    Fails `import tortoise.mcp_bridge` with ModuleNotFoundError and answers the
    environment probe with Python 3.9.6 + an unrelated `tortoise` package path.
    Uses pure POSIX `case` so it works even under a stripped `PATH`.
    """
    fake_py = tmp_path / "python3"
    fake_py.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        '  case "$2" in\n'
        '    *"import tortoise.mcp_bridge"*)\n'
        '      echo "ModuleNotFoundError: No module named \'tortoise.mcp_bridge\'" >&2\n'
        "      exit 1\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        'printf \'%s\\n\' \'{"version": [3, 9, 6], "tortoise_file": "/fake/py39/site-packages/tortoise/__init__.py"}\'\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    return fake_py


def test_pyproject_exposes_tortoise_mcp_bridge_console_script():
    """#17674: pyproject.toml exposes the distribution-unique `tortoise-mcp-bridge` script."""
    import tomllib

    from tortoise import mcp_bridge

    repo_root = Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject.get("project", {}).get("scripts", {})
    assert scripts.get("tortoise-mcp-bridge") == "tortoise.mcp_bridge:main", (
        f"pyproject.toml must declare tortoise-mcp-bridge -> tortoise.mcp_bridge:main; "
        f"got {scripts!r}"
    )
    client_pyproject = tomllib.loads(
        (repo_root / "client" / "pyproject.toml").read_text(encoding="utf-8")
    )
    client_scripts = client_pyproject.get("project", {}).get("scripts", {})
    assert client_scripts.get("tortoise-mcp-bridge") == "tortoise.mcp_bridge:main", (
        f"client/pyproject.toml must declare tortoise-mcp-bridge -> tortoise.mcp_bridge:main; "
        f"got {client_scripts!r}"
    )
    assert callable(mcp_bridge.main)


def test_bridge_entry_defaults_to_console_script_and_overrides_legacy_base_args(
        project, sandbox_home):
    """#17674: default entry emits `tortoise-mcp-bridge` + empty `args` (and keeps explicit python)."""
    default_entry = harness_onboard.bridge_entry(harness="pi")
    assert default_entry["command"] == harness_onboard.DEFAULT_BRIDGE_COMMAND
    assert default_entry["command"] == "tortoise-mcp-bridge"
    assert default_entry["args"] == []

    explicit_py = harness_onboard.bridge_entry(harness="pi", python="python3.12")
    assert explicit_py["command"] == "python3.12"
    assert explicit_py["args"] == ["-m", "tortoise.mcp_bridge"]

    explicit_script = harness_onboard.bridge_entry(
        harness="pi", python="/opt/venv/bin/tortoise-mcp-bridge"
    )
    assert explicit_script["command"] == "/opt/venv/bin/tortoise-mcp-bridge"
    assert explicit_script["args"] == []

    # Under pi's per-field layer merge, a repo entry using `tortoise-mcp-bridge`
    # must NOT inherit `args: ["-m", "tortoise.mcp_bridge"]` from a legacy base.
    _base_layer(sandbox_home, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    harness_onboard.write_config("pi", project)
    _src, merged, _read, _status = mcp_selfcheck.read_entry("pi", project_dir=project)
    assert merged is not None
    assert merged["command"] == "tortoise-mcp-bridge"
    assert merged["args"] == [], (
        f"repo console-script entry inherited legacy base args: {merged!r}"
    )


def test_forwards_over_http_recognizes_bridge_console_script_and_rejects_lookalikes(project):
    """#17674: `_forwards_over_http` recognizes exact `tortoise-mcp-bridge` basenames only."""
    for cmd in ("tortoise-mcp-bridge", "/opt/venv/bin/tortoise-mcp-bridge",
                "C:/venv/Scripts/tortoise-mcp-bridge.exe"):
        _write_config(project, {
            "type": "stdio",
            "command": cmd,
            "args": [],
            "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        })
        assert mcp_selfcheck._forwards_over_http("pi", project_dir=project) is True, cmd

    for cmd in ("tortoise-mcp-bridge-old", "my-tortoise-mcp-bridge", "python3"):
        _write_config(project, {
            "type": "stdio",
            "command": cmd,
            "args": [],
            "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        })
        assert mcp_selfcheck._forwards_over_http("pi", project_dir=project) is False, cmd

    # Legacy `python3 -m tortoise.mcp_bridge` compatibility remains recognized.
    _write_config(project, {
        "type": "stdio",
        "command": "python3",
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    assert mcp_selfcheck._forwards_over_http("pi", project_dir=project) is True


def test_python_lacks_tortoise_names_version_and_pypi_tortoise_collision(
        project, tmp_path):
    """#17674: `python-lacks-tortoise` names interpreter, Python >= 3.12, and ORM collision."""
    fake_py = _make_fake_py39_with_orm_collision(tmp_path)
    _write_config(project, {
        "type": "stdio",
        "command": str(fake_py),
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, verdict.line()
    assert verdict.exit_code == 1
    assert str(fake_py) in verdict.detail
    assert "3.9.6" in verdict.detail and "3.12" in verdict.detail, verdict.detail
    assert "Tortoise ORM" in verdict.detail, verdict.detail
    assert "/fake/py39/site-packages/tortoise/__init__.py" in verdict.detail, verdict.detail
    assert "tortoise-graph" in verdict.fix and "tortoise-mcp-bridge" in verdict.fix, verdict.fix

    # A legacy `-m` entry for another Tortoise module (e.g. `tortoise.mcp_server`)
    # must get an interpreter/install remedy, not the hosted bridge console script.
    srv_bin = tmp_path / "srv-bin"
    srv_bin.mkdir()
    server_py = srv_bin / "python3"
    server_py.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  echo \"ModuleNotFoundError: No module named 'tortoise.mcp_server'\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "printf '%s\\n' '{\"version\": [3, 9, 6], \"tortoise_file\": \"/fake/py39/site-packages/tortoise/__init__.py\"}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    server_py.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": str(server_py),
        "args": ["-m", "tortoise.mcp_server"],
        "env": {"TORTOISE_DB_URI": "docker://localhost:6379"},
    })
    local_verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert local_verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, local_verdict.line()
    assert "install tortoise" in local_verdict.fix, local_verdict.fix
    assert "tortoise-mcp-bridge" not in local_verdict.fix, local_verdict.fix


def test_bridge_console_script_with_missing_or_broken_shebang_is_diagnosed(
        project, tmp_path, monkeypatch):
    """#17674: `tortoise-mcp-bridge` missing on PATH, dead shebang, or bad Python fails loudly."""
    import os

    # 1. Missing on PATH -> command-missing naming `pip install tortoise-graph` and >= 3.12.
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    missing = mcp_selfcheck.classify("pi", project_dir=project)
    assert missing.status == mcp_selfcheck.COMMAND_MISSING, missing.line()
    assert "tortoise-graph" in missing.fix and "3.12" in missing.fix, missing.fix

    # 2. Script on PATH with deleted venv shebang -> command-missing naming the shebang path.
    dead_bin = tmp_path / "dead-bin"
    dead_bin.mkdir()
    dead_script = dead_bin / "tortoise-mcp-bridge"
    dead_script.write_text("#!/nonexistent/17674/venv/bin/python3\n", encoding="utf-8")
    dead_script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{dead_bin}{os.pathsep}{empty_bin}")
    broken = mcp_selfcheck.classify("pi", project_dir=project)
    assert broken.status == mcp_selfcheck.COMMAND_MISSING, broken.line()
    assert "/nonexistent/17674/venv/bin/python3" in broken.detail, broken.detail

    # 3. Script on PATH whose shebang Python is 3.9 with PyPI tortoise -> python-lacks-tortoise.
    fake_py = _make_fake_py39_with_orm_collision(tmp_path)
    orm_bin = tmp_path / "orm-bin"
    orm_bin.mkdir()
    orm_script = orm_bin / "tortoise-mcp-bridge"
    orm_script.write_text(f"#!{fake_py}\n", encoding="utf-8")
    orm_script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{orm_bin}{os.pathsep}{empty_bin}")
    lacks = mcp_selfcheck.classify("pi", project_dir=project)
    assert lacks.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, lacks.line()
    assert "3.9.6" in lacks.detail and "Tortoise ORM" in lacks.detail, lacks.detail


def test_onboard_rejects_entries_whose_command_fails_import_tortoise_mcp_bridge(
        project, tmp_path, monkeypatch):
    """#17674 target: 0 entries accepted by `tortoise onboard` whose command fails import."""
    from types import SimpleNamespace

    from tortoise import __main__ as cli

    fake_py = _make_fake_py39_with_orm_collision(tmp_path)
    result = harness_onboard.onboard(
        "pi", project_dir=project, python=str(fake_py), live=False, hooks=False
    )
    assert not result.ok
    assert result.verdict is not None
    assert result.verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, result.verdict.line()
    assert result.verdict.exit_code == 1
    assert not (project / "AGENTS.md").exists(), (
        "onboard must not write MCP-first instructions when import tortoise.mcp_bridge fails"
    )
    assert any("NOT written" in r for r in result.refusals), result.refusals

    # CLI path with `tortoise-mcp-bridge` missing on PATH must also exit non-zero.
    empty_bin = tmp_path / "empty-cli-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    scratch = tmp_path / "scratch-cwd"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    rc = cli._cmd_onboard_harness(SimpleNamespace(
        harness="pi", dir=str(project), url=None,
        dry_run=False, verify=False, no_verify=True,
        no_hooks=True, no_instructions=False, uninstall=False,
        scope="project",
    ))
    assert rc == 1, f"expected non-zero exit when bridge command cannot run, got {rc}"
    assert not (project / "AGENTS.md").exists()


def test_pip_sh_exec_wrapper_broken_and_lacking_bridge_fail_onboarding(
        project, tmp_path, monkeypatch):
    """#17674 R1 F1: pip's `#!/bin/sh` + `'''exec'` wrapper is parsed and validated."""
    import os

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1. pip wrapper pointing at a removed venv with a space in its path.
        dead_bin = tmp_path / "pip-dead-bin"
        dead_bin.mkdir()
        dead_wrapper = dead_bin / "tortoise-mcp-bridge"
        dead_wrapper.write_text(
            "#!/bin/sh\n"
            "'''exec' \"/missing env/bin/python\" \"$0\" \"$@\"\n"
            "' '''\n",
            encoding="utf-8",
        )
        dead_wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{dead_bin}{os.pathsep}{os.environ.get('PATH', '')}")

        res_missing = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_missing.ok
        assert res_missing.verdict is not None
        assert res_missing.verdict.status == mcp_selfcheck.COMMAND_MISSING, (
            res_missing.verdict.line()
        )
        assert "/missing env/bin/python" in res_missing.verdict.detail
        assert not (project / "AGENTS.md").exists()

        # 2. pip wrapper pointing at a Python 3.9 interpreter with PyPI tortoise ORM.
        fake_py = _make_fake_py39_with_orm_collision(tmp_path)
        orm_bin = tmp_path / "pip-orm-bin"
        orm_bin.mkdir()
        orm_wrapper = orm_bin / "tortoise-mcp-bridge"
        orm_wrapper.write_text(
            "#!/bin/sh\n"
            f"'''exec' \"{fake_py}\" \"$0\" \"$@\"\n"
            "' '''\n",
            encoding="utf-8",
        )
        orm_wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{orm_bin}{os.pathsep}{os.environ.get('PATH', '')}")

        res_orm = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_orm.ok
        assert res_orm.verdict is not None
        assert res_orm.verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, (
            res_orm.verdict.line()
        )
        assert "3.9.6" in res_orm.verdict.detail
        assert not (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_non_executable_explicit_path_and_opaque_binary_cannot_pass_live_onboarding(
        project, tmp_path, monkeypatch):
    """#17674 R1 F2: non-executable paths fail `command-missing`; opaque binaries abstain."""
    import os

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1. Mode-0644 explicit-path launcher with a valid Python shebang.
        non_exec = tmp_path / "tortoise-mcp-bridge"
        non_exec.write_text(f"#!{sys.executable}\n", encoding="utf-8")
        non_exec.chmod(0o644)

        res_non_exec = harness_onboard.onboard(
            "pi", project_dir=project, python=str(non_exec), hooks=False
        )
        assert not res_non_exec.ok
        assert res_non_exec.verdict is not None
        assert res_non_exec.verdict.status == mcp_selfcheck.COMMAND_MISSING, (
            res_non_exec.verdict.line()
        )
        assert "not executable" in res_non_exec.verdict.detail
        assert not (project / "AGENTS.md").exists()

        # 2. Executable invalid binary named `tortoise-mcp-bridge` on PATH.
        bin_dir = tmp_path / "elf-bin"
        bin_dir.mkdir()
        elf_launcher = bin_dir / "tortoise-mcp-bridge"
        elf_launcher.write_bytes(b"\x7fELF\x00\x00\x00\x00")
        elf_launcher.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        res_elf = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_elf.ok
        assert res_elf.verdict is not None
        assert res_elf.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_elf.verdict.line()
        )
        assert res_elf.verdict.exit_code == 3
        assert not (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_console_script_import_probe_uses_script_mode_sys_path_and_shebang_flags(
        project, tmp_path, monkeypatch):
    """#17674 R1 F3: script-mode `sys.path[0]` and shebang flags (`-S`, `env -S`) are honored."""
    import os
    import venv

    empty_venv = tmp_path / "empty-venv"
    venv.create(empty_venv, with_pip=False, symlinks=True)
    empty_py = empty_venv / "bin" / "python"

    # 1. Empty venv launcher MUST fail even when cwd contains `tortoise/mcp_bridge.py`.
    cwd_with_tortoise = tmp_path / "cwd-with-tortoise"
    (cwd_with_tortoise / "tortoise").mkdir(parents=True)
    (cwd_with_tortoise / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (cwd_with_tortoise / "tortoise" / "mcp_bridge.py").write_text("", encoding="utf-8")
    monkeypatch.chdir(cwd_with_tortoise)

    bin_empty = tmp_path / "bin-empty"
    bin_empty.mkdir()
    launcher_empty = bin_empty / "tortoise-mcp-bridge"
    launcher_empty.write_text(f"#!{empty_py}\n", encoding="utf-8")
    launcher_empty.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_empty}{os.pathsep}{os.environ.get('PATH', '')}")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_empty = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_empty.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_empty.line()

    # 2. Stray `cwd/tortoise.py` MUST NOT break a working installed launcher.
    cwd_with_shadow = tmp_path / "cwd-with-shadow"
    cwd_with_shadow.mkdir()
    (cwd_with_shadow / "tortoise.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(cwd_with_shadow)

    bin_good = tmp_path / "bin-good"
    bin_good.mkdir()
    launcher_good = bin_good / "tortoise-mcp-bridge"
    launcher_good.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    launcher_good.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_good}{os.pathsep}{os.environ.get('PATH', '')}")
    v_good = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_good.status == mcp_selfcheck.RESOLVES_UNPROBED, v_good.line()

    # 3. `-S` in direct shebang or `env -S` disables site-packages and MUST fail.
    for idx, header in enumerate((
        f"#!{sys.executable} -S\n",
        f"#!/usr/bin/env -S {sys.executable} -S\n",
    )):
        bin_flag = tmp_path / f"bin-flag-{idx}"
        bin_flag.mkdir()
        launcher_flag = bin_flag / "tortoise-mcp-bridge"
        launcher_flag.write_text(header, encoding="utf-8")
        launcher_flag.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_flag}{os.pathsep}{os.environ.get('PATH', '')}")
        v_flag = mcp_selfcheck.classify("pi", project_dir=project)
        assert v_flag.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, (
            header, v_flag.line()
        )


def test_shebang_kernel_argument_semantics_reject_multi_token_launchers(
        project, tmp_path, monkeypatch):
    """#17674 R2 F1: multi-token shebangs are one kernel arg on Linux -> abstain, not OK."""
    import os

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        monkeypatch.setenv("TORTOISE_MCP_URL", url)
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        launcher_body = (
            "import sys\n"
            "from tortoise.mcp_bridge import main\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        )
        for idx, header in enumerate((
            f"#!{sys.executable} -u -B\n",
            "#!/usr/bin/env python3 -u\n",
            "#!/usr/bin/env python3 -S\n",
        )):
            bin_bad = tmp_path / f"bad-shebang-{idx}"
            bin_bad.mkdir()
            launcher = bin_bad / "tortoise-mcp-bridge"
            launcher.write_text(header + launcher_body, encoding="utf-8")
            launcher.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_bad}{os.pathsep}{os.environ.get('PATH', '')}")
            _write_config(project, {
                "type": "stdio",
                "command": "tortoise-mcp-bridge",
                "args": [],
                "env": {"TORTOISE_MCP_URL": url},
            })
            verdict = mcp_selfcheck.check("pi", project_dir=project, live=True)
            assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (header, verdict.line())
            assert not verdict.ok, (header, verdict.line())
            assert verdict.exit_code == 3, (header, verdict.exit_code)

        # `env -S` is the portable split form; this launcher actually starts.
        good_bin = tmp_path / "good-shebang"
        good_bin.mkdir()
        good = good_bin / "tortoise-mcp-bridge"
        good.write_text(f"#!/usr/bin/env -S {sys.executable} -u\n" + launcher_body, encoding="utf-8")
        good.chmod(0o755)
        monkeypatch.setenv("PATH", f"{good_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        _write_config(project, {
            "type": "stdio",
            "command": "tortoise-mcp-bridge",
            "args": [],
            "env": {"TORTOISE_MCP_URL": url},
        })
        v_good = mcp_selfcheck.check("pi", project_dir=project, live=True)
        assert v_good.status == mcp_selfcheck.OK, v_good.line()
    finally:
        server.shutdown()
        server.server_close()


def test_windows_pe_console_script_launcher_is_verified_not_abstained(
        project, tmp_path, monkeypatch):
    """#17674 R2/R4: valid Windows PE+ZIP `.exe` verifies; truncated `.exe` abstains."""
    import io
    import zipfile

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("__main__.py", "from tortoise.mcp_bridge import main\nmain()\n")
    pe_header = b"MZ\x90\x00" + b"\x00" * 64 + b'#!"' + str(sys.executable).encode() + b'"\n'

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1. Truncated `.exe` (no ZIP payload) MUST abstain and not write AGENTS.md.
        trunc_exe = tmp_path / "trunc" / "tortoise-mcp-bridge.exe"
        trunc_exe.parent.mkdir()
        trunc_exe.write_bytes(pe_header)
        trunc_exe.chmod(0o755)
        res_trunc = harness_onboard.onboard(
            "pi", project_dir=project, python=str(trunc_exe), hooks=False
        )
        assert not res_trunc.ok
        assert res_trunc.verdict is not None
        assert res_trunc.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_trunc.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 2. Complete PE + shebang + ZIP containing `__main__.py` verifies OK.
        exe = tmp_path / "full" / "tortoise-mcp-bridge.exe"
        exe.parent.mkdir()
        exe.write_bytes(pe_header + zip_buf.getvalue())
        exe.chmod(0o755)
        res = harness_onboard.onboard(
            "pi", project_dir=project, python=str(exe), hooks=False
        )
        assert res.ok, res.verdict.line() if res.verdict else "no verdict"
        assert (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_missing_transitive_dependency_and_namespace_package_not_misdiagnosed_as_orm(
        project, tmp_path, monkeypatch):
    """#17674 R1 F4: missing dependency -> `server-error`; namespace pkg -> no ORM claim."""
    import venv

    empty_venv = tmp_path / "dep-venv"
    venv.create(empty_venv, with_pip=False, symlinks=True)
    empty_py = empty_venv / "bin" / "python"
    monkeypatch.chdir(tmp_path)

    # 1. `tortoise/mcp_bridge.py` exists but raises on a missing dependency.
    pkg_dep = tmp_path / "pkg-dep"
    (pkg_dep / "tortoise").mkdir(parents=True)
    (pkg_dep / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dep / "tortoise" / "mcp_bridge.py").write_text(
        "import nonexistent_dependency_17674\n", encoding="utf-8"
    )
    monkeypatch.setenv("PYTHONPATH", str(pkg_dep))
    _write_config(project, {
        "type": "stdio",
        "command": str(empty_py),
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_dep = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_dep.status == mcp_selfcheck.SERVER_ERROR, v_dep.line()
    assert "nonexistent_dependency_17674" in v_dep.detail, v_dep.detail
    assert "Tortoise ORM" not in v_dep.detail, v_dep.detail

    # 2. Namespace package `tortoise/` (no `__init__.py`, no `mcp_bridge.py`).
    pkg_ns = tmp_path / "pkg-ns"
    (pkg_ns / "tortoise").mkdir(parents=True)
    monkeypatch.setenv("PYTHONPATH", str(pkg_ns))
    v_ns = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_ns.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_ns.line()
    assert "namespace package" in v_ns.detail, v_ns.detail
    assert "Tortoise ORM" not in v_ns.detail, v_ns.detail


def test_probe_preserves_harness_cwd_for_relative_pythonpath(
        project, tmp_path, monkeypatch):
    """#17674 R2 F1: relative `PYTHONPATH` resolves in harness cwd, not `bin/`."""
    import os
    import venv

    fresh_venv = tmp_path / "rel-pp-venv"
    venv.create(fresh_venv, with_pip=False, symlinks=True)
    venv_py = fresh_venv / "bin" / "python"
    site_pkgs = next((fresh_venv / "lib").glob("python*/site-packages"))
    (site_pkgs / "tortoise").mkdir(parents=True)
    (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
        "def main(): return 0\n", encoding="utf-8"
    )

    # Create a shadowing `tortoise/__init__.py` (no mcp_bridge) under `project/src`.
    shadow_pkg = project / "src" / "tortoise"
    shadow_pkg.mkdir(parents=True)
    (shadow_pkg / "__init__.py").write_text("", encoding="utf-8")

    bin_dir = tmp_path / "rel-bin"
    bin_dir.mkdir()
    launcher = bin_dir / "tortoise-mcp-bridge"
    launcher.write_text(f"#!{venv_py}\n", encoding="utf-8")
    launcher.chmod(0o755)

    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONPATH", "src")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, verdict.line()
    assert str((shadow_pkg / "__init__.py").resolve()) in verdict.detail, verdict.detail


def test_unusable_outer_shebang_and_relative_direct_shebang_are_rejected(
        project, tmp_path, monkeypatch):
    """#17674 R2 F2: broken `env`/`sh` shebangs and relative `#!python3` fail `command-missing`."""
    import os

    for idx, (header, expected_token) in enumerate((
        (f"#!/missing/17674/env {sys.executable}\n", "/missing/17674/env"),
        (f"#!/missing/17674/sh\n'''exec' \"{sys.executable}\" \"$0\" \"$@\"\n' '''\n",
         "/missing/17674/sh"),
        ("#!python3\n", "not an absolute path"),
    )):
        bin_dir = tmp_path / f"outer-bin-{idx}"
        bin_dir.mkdir()
        launcher = bin_dir / "tortoise-mcp-bridge"
        launcher.write_text(header, encoding="utf-8")
        launcher.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        _write_config(project, {
            "type": "stdio",
            "command": "tortoise-mcp-bridge",
            "args": [],
            "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
        })
        verdict = mcp_selfcheck.classify("pi", project_dir=project)
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, (header, verdict.line())
        assert expected_token in verdict.detail, (header, verdict.detail)


def test_console_script_requires_callable_main_entry_point(
        project, tmp_path, monkeypatch):
    """#17674 R2 F3: console-script probe rejects `tortoise.mcp_bridge` lacking callable `main`."""
    import os
    import venv

    empty_venv = tmp_path / "ep-venv"
    venv.create(empty_venv, with_pip=False, symlinks=True)
    empty_py = empty_venv / "bin" / "python"

    bin_dir = tmp_path / "ep-bin"
    bin_dir.mkdir()
    (bin_dir / "tortoise").mkdir()
    (bin_dir / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    bridge_mod = bin_dir / "tortoise" / "mcp_bridge.py"
    bridge_mod.write_text("# missing main\n", encoding="utf-8")
    launcher = bin_dir / "tortoise-mcp-bridge"
    launcher.write_text(f"#!{empty_py}\n", encoding="utf-8")
    launcher.chmod(0o755)

    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_missing_main = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_missing_main.status == mcp_selfcheck.SERVER_ERROR, v_missing_main.line()
    assert "cannot import name 'main'" in v_missing_main.detail, v_missing_main.detail

    # Non-callable `main` also fails.
    bridge_mod.write_text("main = 123\n", encoding="utf-8")
    v_not_callable = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_not_callable.status == mcp_selfcheck.SERVER_ERROR, v_not_callable.line()
    assert "not callable" in v_not_callable.detail, v_not_callable.detail


def test_verbose_python_flag_preserves_missing_module_diagnosis(
        project, tmp_path, monkeypatch):
    """#17674 R2 F4: `-v` cleanup output on stderr must not mask `ModuleNotFoundError`."""
    import os
    import venv

    empty_venv = tmp_path / "verbose-venv"
    venv.create(empty_venv, with_pip=False, symlinks=True)
    empty_py = empty_venv / "bin" / "python"

    bin_dir = tmp_path / "verbose-bin"
    bin_dir.mkdir()
    launcher = bin_dir / "tortoise-mcp-bridge"
    launcher.write_text(f"#!{empty_py} -v\n", encoding="utf-8")
    launcher.chmod(0o755)

    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, verdict.line()
    assert "No module named 'tortoise'" in verdict.detail, verdict.detail
    assert "# clear" not in verdict.detail, verdict.detail


def test_entry_env_overlay_is_applied_to_import_and_environment_probes(
        project, tmp_path, monkeypatch):
    """#17674 R3 F1: entry-level `env.PYTHONPATH` affects import & collision probes."""
    import os
    import venv

    fresh_venv = tmp_path / "env-overlay-venv"
    venv.create(fresh_venv, with_pip=False, symlinks=True)
    venv_py = fresh_venv / "bin" / "python"
    site_pkgs = next((fresh_venv / "lib").glob("python*/site-packages"))
    (site_pkgs / "tortoise").mkdir(parents=True)
    (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
        "def main(): return 0\n", encoding="utf-8"
    )

    shadow_pkg = project / "src" / "tortoise"
    shadow_pkg.mkdir(parents=True)
    (shadow_pkg / "__init__.py").write_text("", encoding="utf-8")

    bin_dir = tmp_path / "env-overlay-bin"
    bin_dir.mkdir()
    launcher = bin_dir / "tortoise-mcp-bridge"
    launcher.write_text(f"#!{venv_py}\n", encoding="utf-8")
    launcher.chmod(0o755)

    monkeypatch.chdir(project)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {
            "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/",
            "PYTHONPATH": "src",
        },
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, verdict.line()
    assert str((shadow_pkg / "__init__.py").resolve()) in verdict.detail, verdict.detail


def test_relative_path_lookup_and_legacy_module_probe_use_project_cwd(
        project, tmp_path, monkeypatch):
    """#17674 R3 F2: relative `PATH=bin:...` and legacy `-m` both resolve in `project_dir`."""
    import os
    import venv

    fresh_venv = tmp_path / "cwd-sync-venv"
    venv.create(fresh_venv, with_pip=False, symlinks=True)
    venv_py = fresh_venv / "bin" / "python"
    site_pkgs = next((fresh_venv / "lib").glob("python*/site-packages"))
    (site_pkgs / "tortoise").mkdir(parents=True)
    (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
        "def main(): return 0\n", encoding="utf-8"
    )

    # 1. Caller cwd has a working `bin/tortoise-mcp-bridge`; `project/bin/tortoise-mcp-bridge`
    # uses `-S` (broken). Running from parent with `project_dir=project` MUST pick `project/bin`.
    caller_dir = tmp_path / "caller-parent"
    (caller_dir / "bin").mkdir(parents=True)
    caller_launcher = caller_dir / "bin" / "tortoise-mcp-bridge"
    caller_launcher.write_text(f"#!{venv_py}\n", encoding="utf-8")
    caller_launcher.chmod(0o755)

    (project / "bin").mkdir(parents=True)
    proj_launcher = project / "bin" / "tortoise-mcp-bridge"
    proj_launcher.write_text(f"#!{venv_py} -S\n", encoding="utf-8")
    proj_launcher.chmod(0o755)

    monkeypatch.chdir(caller_dir)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{os.environ.get('PATH', '')}")
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_rel_path = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_rel_path.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_rel_path.line()

    # 2. Legacy `-m` probe from parent cwd MUST also resolve relative `PYTHONPATH=src`
    # inside `project_dir` (not caller cwd).
    shadow_pkg = project / "src" / "tortoise"
    shadow_pkg.mkdir(parents=True)
    (shadow_pkg / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", "src")
    _write_config(project, {
        "type": "stdio",
        "command": str(venv_py),
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_legacy = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_legacy.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_legacy.line()
    assert str((shadow_pkg / "__init__.py").resolve()) in v_legacy.detail, v_legacy.detail


def test_crlf_spaced_direct_shebang_and_trailing_env_flag_abstain_on_live_check(
        project, tmp_path, monkeypatch):
    """#17674 R3 F3/F4: CRLF header, space-containing direct `#!`, and `env <py> -S` abstain."""
    import os

    spaced_dir = tmp_path / "spaced dir"
    spaced_dir.mkdir()
    spaced_py = spaced_dir / "python3"
    spaced_py.symlink_to(sys.executable)

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")
        for idx, raw_header in enumerate((
            f"#!{sys.executable}\r\n".encode(),
            f"#!{spaced_py}\n".encode(),
            f"#!/usr/bin/env {sys.executable} -S\n".encode(),
            f"#!/usr/bin/env --split-string {sys.executable} -B\n".encode(),
            f"#!{sys.executable}".encode() + b"\xc2\xa0\n",
        )):
            bin_dir = tmp_path / f"abstain-bin-{idx}"
            bin_dir.mkdir()
            launcher = bin_dir / "tortoise-mcp-bridge"
            launcher.write_bytes(
                raw_header
                + b"import sys\nfrom tortoise.mcp_bridge import main\n"
                + b"if __name__ == '__main__':\n    sys.exit(main())\n"
            )
            launcher.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            res = harness_onboard.onboard("pi", project_dir=project, hooks=False)
            assert not res.ok, (raw_header, res.verdict.line() if res.verdict else None)
            assert res.verdict is not None
            assert res.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
                raw_header, res.verdict.line()
            )
            assert res.verdict.exit_code == 3
            assert not (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_invalid_entry_env_returns_named_failure_without_leaking_values(project):
    """#17674 R4 F3: illegal env name or NUL byte returns `command-missing`, never ValueError."""
    secret_val = "tt_super_secret_val_17674"
    for bad_env, expected_detail in (
        ({"A=B": secret_val}, "illegal"),
        ({"FOO": f"{secret_val}\x00tail"}, "NUL byte"),
    ):
        _write_config(project, {
            "type": "stdio",
            "command": sys.executable,
            "args": ["-m", "tortoise.mcp_bridge"],
            "env": bad_env,
        })
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status == mcp_selfcheck.COMMAND_MISSING, (bad_env, verdict.line())
        assert expected_detail in verdict.detail, (bad_env, verdict.detail)
        assert secret_val not in verdict.line(), "env values must never appear in diagnostics"


def test_relative_project_dir_does_not_double_prefix_nested_venv_lookup(
        tmp_path, monkeypatch):
    """#17674 R4 F4: relative `project_dir='nested'` probes outer venv, not `nested/nested`."""
    import venv

    outer = tmp_path / "nested"
    inner = outer / "nested"
    outer.mkdir()
    (outer / ".git").mkdir()
    venv.create(outer, with_pip=False, symlinks=True)
    venv.create(inner, with_pip=False, symlinks=True)
    inner_site = next((inner / "lib").glob("python*/site-packages"))
    (inner_site / "tortoise").mkdir(parents=True)
    (inner_site / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (inner_site / "tortoise" / "mcp_bridge.py").write_text(
        "def main(): return 0\n", encoding="utf-8"
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    for cmd in ("bin/python", "python"):
        _write_config(outer, {
            "type": "stdio",
            "command": cmd,
            "args": ["-m", "tortoise.mcp_bridge"],
            "env": {
                "PATH": "bin",
                "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/",
            },
        })
        verdict = mcp_selfcheck.classify("pi", project_dir=Path("nested"))
        assert verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, (
            cmd, verdict.line()
        )


def test_symlink_followed_by_parent_dotdot_resolves_via_os_not_lexically(
        project, tmp_path, monkeypatch):
    """#17674 R5 F1: `current/../bin` follows `current -> releases/v2` before `..`."""
    import os
    import venv

    empty_venv = tmp_path / "sym-empty-venv"
    venv.create(empty_venv, with_pip=False, symlinks=True)
    empty_py = empty_venv / "bin" / "python"

    # Layout:
    #   project/releases/v2/         (real target of symlink `current`)
    #   project/current -> releases/v2
    #   project/bin/tortoise-mcp-bridge          (WORKING launcher -> lexical wrong target)
    #   project/releases/bin/tortoise-mcp-bridge (BROKEN empty-venv launcher -> real OS target)
    (project / "releases" / "v2").mkdir(parents=True)
    (project / "current").symlink_to(project / "releases" / "v2")

    (project / "bin").mkdir()
    good_launcher = project / "bin" / "tortoise-mcp-bridge"
    good_launcher.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    good_launcher.chmod(0o755)

    (project / "releases" / "bin").mkdir()
    bad_launcher = project / "releases" / "bin" / "tortoise-mcp-bridge"
    bad_launcher.write_text(f"#!{empty_py}\n", encoding="utf-8")
    bad_launcher.chmod(0o755)

    monkeypatch.chdir(project)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    # 1. Explicit relative command `current/../bin/tortoise-mcp-bridge`.
    _write_config(project, {
        "type": "stdio",
        "command": "current/../bin/tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_explicit = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_explicit.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_explicit.line()

    # 2. Bare command resolved via `PATH=current/../bin`.
    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {
            "PATH": f"current/../bin{os.pathsep}{os.environ.get('PATH', '')}",
            "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/",
        },
    })
    v_path = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_path.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_path.line()

    # 3. `cwd="current/.."` with relative command `bin/tortoise-mcp-bridge`.
    _write_config(project, {
        "type": "stdio",
        "command": "bin/tortoise-mcp-bridge",
        "args": [],
        "cwd": "current/..",
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_cwd = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_cwd.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_cwd.line()


def test_damaged_pe_zip_member_and_incomplete_pip_exec_wrapper_abstain(
        project, tmp_path, monkeypatch):
    """#17674 R5 F2/F3: malformed PE ZIP payloads and unsupported pip wrappers abstain."""
    import binascii
    import io
    import os
    import struct
    import zipfile

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("__main__.py", "from tortoise.mcp_bridge import main\nmain()\n")
    damaged_zip = b"X" + zip_buf.getvalue()[1:]  # corrupt local file header magic, EOCD intact
    pe_header = b"MZ\x90\x00" + b"\x00" * 64 + b'#!"' + str(sys.executable).encode() + b'"\n'

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1. PE `.exe` with damaged ZIP local header -> abstain (exit 3), no AGENTS.md.
        bad_exe = tmp_path / "damaged" / "tortoise-mcp-bridge.exe"
        bad_exe.parent.mkdir()
        bad_exe.write_bytes(pe_header + damaged_zip)
        bad_exe.chmod(0o755)
        res_exe = harness_onboard.onboard(
            "pi", project_dir=project, python=str(bad_exe), hooks=False
        )
        assert not res_exe.ok
        assert res_exe.verdict is not None
        assert res_exe.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_exe.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        launcher_body = (
            "import sys\n"
            "from tortoise.mcp_bridge import main\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        )
        # 2. pip `#!/bin/sh` wrapper omitting `"$0" "$@"` -> abstain (exit 3), no AGENTS.md.
        bin_dir = tmp_path / "incomplete-sh-bin"
        bin_dir.mkdir()
        bad_sh = bin_dir / "tortoise-mcp-bridge"
        bad_sh.write_text(
            f"#!/bin/sh\n'''exec' \"{sys.executable}\"\n' '''\n" + launcher_body,
            encoding="utf-8",
        )
        bad_sh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        res_sh = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_sh.ok
        assert res_sh.verdict is not None
        assert res_sh.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_sh.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 3. Single-quoted '$0' passes a literal file name instead of the script -> abstain.
        single_bin = tmp_path / "single-quote-sh-bin"
        single_bin.mkdir()
        single_sh = single_bin / "tortoise-mcp-bridge"
        single_sh.write_text(
            f"#!/bin/sh\n'''exec' \"{sys.executable}\" '$0' '$@'\n' '''\n" + launcher_body,
            encoding="utf-8",
        )
        single_sh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{single_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        res_sq = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_sq.ok
        assert res_sq.verdict is not None
        assert res_sq.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_sq.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 4. PE+ZIP with a malformed UTF-8 central-directory filename -> abstain, no crash.
        bad_name = b"\xff.py"
        member_data = b"pass\n"
        crc = binascii.crc32(member_data) & 0xFFFFFFFF
        local = struct.pack(
            "<IHHHHHIIIHH", 0x04034B50, 20, 0x800, 0, 0, 0, crc,
            len(member_data), len(member_data), len(bad_name), 0,
        ) + bad_name + member_data
        central = struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x800, 0, 0, 0, crc,
            len(member_data), len(member_data), len(bad_name), 0, 0, 0, 0, 0, 0,
        ) + bad_name
        eocd = struct.pack(
            "<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(central), len(local), 0
        )
        bad_utf8_exe = tmp_path / "bad-utf8" / "tortoise-mcp-bridge.exe"
        bad_utf8_exe.parent.mkdir()
        bad_utf8_exe.write_bytes(pe_header + local + central + eocd)
        bad_utf8_exe.chmod(0o755)
        res_utf8 = harness_onboard.onboard(
            "pi", project_dir=project, python=str(bad_utf8_exe), hooks=False
        )
        assert not res_utf8.ok
        assert res_utf8.verdict is not None
        assert res_utf8.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_utf8.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_shebang_preserves_raw_interpreter_argv0_and_rejects_missing_parent_dir(
        project, tmp_path, monkeypatch):
    """#17674 R6 F1/F2: preserve raw shebang `argv[0]` for venv prefix; reject `missing/..`."""
    import venv

    good_venv = tmp_path / "r6-good-venv"
    venv.create(good_venv, with_pip=False, symlinks=True)
    site_pkgs = next((good_venv / "lib").glob("python*/site-packages"))
    (site_pkgs / "tortoise").mkdir(parents=True)
    (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
        "def main(): return 0\n", encoding="utf-8"
    )
    (good_venv / "v2").mkdir()
    (project / "current").symlink_to(good_venv / "v2")

    monkeypatch.chdir(project)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    # 1. Shebang `#!<P>/current/../bin/python`: OS runs `V/bin/python` with
    # argv[0]=`<P>/current/../bin/python` so CPython computes sys.prefix=base_prefix
    # (no venv site-packages -> ModuleNotFoundError). Verifier must NOT rewrite it to `V/bin/python`.
    launcher = project / "tortoise-mcp-bridge"
    launcher.write_text(
        f"#!{project}/current/../bin/python\n"
        "from tortoise.mcp_bridge import main\n"
        "main()\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": str(launcher),
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_shebang = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_shebang.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, v_shebang.line()

    # 2. Nonexistent intermediate directory `P/missing/../tortoise-mcp-bridge` MUST fail ENOENT.
    valid_launcher = project / "valid-dir" / "tortoise-mcp-bridge"
    valid_launcher.parent.mkdir()
    valid_launcher.write_text(f"#!{good_venv / 'bin' / 'python'}\n", encoding="utf-8")
    valid_launcher.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": f"{valid_launcher.parent}/missing/../tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_missing_mid = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_missing_mid.status == mcp_selfcheck.COMMAND_MISSING, v_missing_mid.line()


def test_symlink_loop_and_file_cwd_do_not_crash_the_verifier(
        project, tmp_path, monkeypatch):
    """#17674: a symlink loop or a file used as `cwd` returns a verdict, never RuntimeError."""
    root = tmp_path / "loop-case"
    root.mkdir()
    a = root / "a"
    b = root / "b"
    a.symlink_to(b)
    b.symlink_to(a)

    _write_config(project, {
        "type": "stdio",
        "command": str(a / "x"),
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_cmd = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_cmd.status == mcp_selfcheck.COMMAND_MISSING, v_cmd.line()

    _write_config(project, {
        "type": "stdio",
        "command": "tortoise-mcp-bridge",
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/",
                "PATH": str(a)},
    })
    v_path = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_path.status == mcp_selfcheck.COMMAND_MISSING, v_path.line()

    _write_config(project, {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "tortoise.mcp_bridge"],
        "cwd": str(a / "x"),
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_loop_cwd = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_loop_cwd.status == mcp_selfcheck.CWD_MISSING, v_loop_cwd.line()

    file_cwd = root / "a-file"
    file_cwd.write_text("not a directory", encoding="utf-8")
    _write_config(project, {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "tortoise.mcp_bridge"],
        "cwd": str(file_cwd),
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_file_cwd = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_file_cwd.status == mcp_selfcheck.CWD_MISSING, v_file_cwd.line()
    assert "not a directory" in v_file_cwd.detail, v_file_cwd.detail


def test_trailing_slash_on_command_or_shebang_fails_and_wrapper_and_truncated_launchers_behave_honestly(
        project, tmp_path, monkeypatch):
    """#17674 R7: trailing `/` fails `command-missing`; pip wrapper strict UTF-8 + multi-space; truncated launchers abstain."""
    import io
    import os
    import zipfile

    launcher_body = (
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1a. Trailing `/` on configured script path -> ENOTDIR at execve -> command-missing.
        real_script = tmp_path / "slash-cmd" / "tortoise-mcp-bridge"
        real_script.parent.mkdir()
        real_script.write_text(f"#!{sys.executable}\n{launcher_body}", encoding="utf-8")
        real_script.chmod(0o755)
        res_cmd_slash = harness_onboard.onboard(
            "pi", project_dir=project, python=f"{real_script}/", hooks=False
        )
        assert not res_cmd_slash.ok
        assert res_cmd_slash.verdict is not None
        assert res_cmd_slash.verdict.status == mcp_selfcheck.COMMAND_MISSING, (
            res_cmd_slash.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 1b. Trailing `/` on direct `#!` interpreter -> ENOTDIR at execve -> command-missing.
        shebang_slash = tmp_path / "slash-interp" / "tortoise-mcp-bridge"
        shebang_slash.parent.mkdir()
        shebang_slash.write_text(f"#!{sys.executable}/\n{launcher_body}", encoding="utf-8")
        shebang_slash.chmod(0o755)
        res_interp_slash = harness_onboard.onboard(
            "pi", project_dir=project, python=str(shebang_slash), hooks=False
        )
        assert not res_interp_slash.ok
        assert res_interp_slash.verdict is not None
        assert res_interp_slash.verdict.status == mcp_selfcheck.COMMAND_MISSING, (
            res_interp_slash.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 2a. Undecodable byte `0xff` inside `"$0"` in pip wrapper -> abstain (exit 3).
        bad_utf8_sh = tmp_path / "bad-utf8-sh" / "tortoise-mcp-bridge"
        bad_utf8_sh.parent.mkdir()
        bad_utf8_sh.write_bytes(
            b"#!/bin/sh\n'''exec' \"" + str(sys.executable).encode()
            + b"\" \"$0\xff\" \"$@\"\n' '''\n" + launcher_body.encode()
        )
        bad_utf8_sh.chmod(0o755)
        res_bad_utf8 = harness_onboard.onboard(
            "pi", project_dir=project, python=str(bad_utf8_sh), hooks=False
        )
        assert not res_bad_utf8.ok
        assert res_bad_utf8.verdict is not None
        assert res_bad_utf8.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_bad_utf8.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 3a. Empty `#!<py>\n` launcher (no Python body) -> abstain (exit 3).
        empty_script = tmp_path / "empty-script" / "tortoise-mcp-bridge"
        empty_script.parent.mkdir()
        empty_script.write_text(f"#!{sys.executable}\n", encoding="utf-8")
        empty_script.chmod(0o755)
        res_empty = harness_onboard.onboard(
            "pi", project_dir=project, python=str(empty_script), hooks=False
        )
        assert not res_empty.ok
        assert res_empty.verdict is not None
        assert res_empty.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_empty.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 3b. Pip wrapper missing closing line-3 `' '''` -> SyntaxError -> abstain (exit 3).
        unclosed_sh = tmp_path / "unclosed-sh" / "tortoise-mcp-bridge"
        unclosed_sh.parent.mkdir()
        unclosed_sh.write_text(
            f"#!/bin/sh\n'''exec' \"{sys.executable}\" \"$0\" \"$@\"\n{launcher_body}",
            encoding="utf-8",
        )
        unclosed_sh.chmod(0o755)
        res_unclosed = harness_onboard.onboard(
            "pi", project_dir=project, python=str(unclosed_sh), hooks=False
        )
        assert not res_unclosed.ok
        assert res_unclosed.verdict is not None
        assert res_unclosed.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_unclosed.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 3c. PE+ZIP `.exe` whose `__main__.py` does not invoke `tortoise.mcp_bridge:main` -> abstain.
        noop_zip = io.BytesIO()
        with zipfile.ZipFile(noop_zip, "w") as zf:
            zf.writestr("__main__.py", "pass\n")
        pe_header = b"MZ\x90\x00" + b"\x00" * 64 + b'#!"' + str(sys.executable).encode() + b'"\n'
        noop_exe = tmp_path / "noop-exe" / "tortoise-mcp-bridge.exe"
        noop_exe.parent.mkdir()
        noop_exe.write_bytes(pe_header + noop_zip.getvalue())
        noop_exe.chmod(0o755)
        res_noop_exe = harness_onboard.onboard(
            "pi", project_dir=project, python=str(noop_exe), hooks=False
        )
        assert not res_noop_exe.ok
        assert res_noop_exe.verdict is not None
        assert res_noop_exe.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, (
            res_noop_exe.verdict.line()
        )
        assert not (project / "AGENTS.md").exists()

        # 2b. Working pip wrapper with two ASCII spaces between `"$0"` and `"$@"` -> OK + AGENTS.md.
        good_sh = tmp_path / "two-space-sh" / "tortoise-mcp-bridge"
        good_sh.parent.mkdir()
        good_sh.write_text(
            f"#!/bin/sh\n'''exec' \"{sys.executable}\" \"$0\"  \"$@\"\n' '''\n{launcher_body}",
            encoding="utf-8",
        )
        good_sh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{good_sh.parent}{os.pathsep}{os.environ.get('PATH', '')}")
        res_good_sh = harness_onboard.onboard(
            "pi", project_dir=project, python=str(good_sh), hooks=False
        )
        assert res_good_sh.ok, res_good_sh.verdict.line() if res_good_sh.verdict else "no verdict"
        assert (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_non_bmp_and_nbsp_install_paths_verify_ok(project, tmp_path, monkeypatch):
    """#17674 R8: valid non-BMP (emoji) and U+00A0 (NBSP) install paths verify OK."""
    import os
    import venv

    launcher_body = (
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        for label, dir_name in (("emoji", "project🐢"), ("nbsp", "My\u00a0Project")):
            case_proj = tmp_path / f"proj-{label}"
            case_proj.mkdir()
            (case_proj / ".git").mkdir()
            venv_dir = tmp_path / dir_name
            venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
            site_pkgs = next(venv_dir.glob("lib/python*/site-packages"))
            (site_pkgs / "tortoise").mkdir()
            (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
            (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
                "def main():\n    return 0\n", encoding="utf-8"
            )
            bin_dir = venv_dir / "bin"
            venv_py = bin_dir / "python"
            launcher = bin_dir / "tortoise-mcp-bridge"
            launcher.write_text(f"#!{venv_py}\n{launcher_body}", encoding="utf-8")
            launcher.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            res = harness_onboard.onboard("pi", project_dir=case_proj, hooks=False)
            assert res.ok, (label, res.verdict.line() if res.verdict else "no verdict")
            assert (case_proj / "AGENTS.md").exists(), label
    finally:
        server.shutdown()
        server.server_close()


def test_darwin_hash_in_direct_shebang_and_uv_relocatable_wrapper(
        project, tmp_path, monkeypatch):
    """#17674 R9: Darwin `#` in direct `#!` does not pass OK; `uv --relocatable` verifies OK and checks PATH helpers."""
    import os
    import venv

    launcher_body = (
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )

    def _make_venv(name: str) -> Path:
        venv_dir = tmp_path / name
        venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
        site_pkgs = next(venv_dir.glob("lib/python*/site-packages"))
        (site_pkgs / "tortoise").mkdir()
        (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
        (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
            "def main():\n    return 0\n", encoding="utf-8"
        )
        return venv_dir

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")
        base_path = os.environ.get("PATH", "")

        # 1a. On Darwin, `#` in a direct `#!` path truncates the interpreter line.
        monkeypatch.setattr(mcp_selfcheck.sys, "platform", "darwin")
        hash_venv = _make_venv("project#1")
        hash_launcher = hash_venv / "bin" / "tortoise-mcp-bridge"
        hash_launcher.write_text(f"#!{hash_venv / 'bin' / 'python'}\n{launcher_body}", encoding="utf-8")
        hash_launcher.chmod(0o755)
        monkeypatch.setenv("PATH", f"{hash_venv / 'bin'}{os.pathsep}{base_path}")
        res_hash = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_hash.ok
        assert res_hash.verdict is not None
        assert res_hash.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, res_hash.verdict.line()
        assert not (project / "AGENTS.md").exists()

        # 1b. Control: `Project#1 with spaces` uses `#!/bin/sh` + quoted line 2 -> OK on Darwin.
        spaced_hash_venv = _make_venv("Project#1 with spaces")
        spaced_hash_launcher = spaced_hash_venv / "bin" / "tortoise-mcp-bridge"
        spaced_hash_launcher.write_text(
            f"#!/bin/sh\n'''exec' '{spaced_hash_venv / 'bin' / 'python'}' \"$0\" \"$@\"\n' '''\n{launcher_body}",
            encoding="utf-8",
        )
        spaced_hash_launcher.chmod(0o755)
        proj_spaced = tmp_path / "proj-spaced-hash"
        proj_spaced.mkdir()
        (proj_spaced / ".git").mkdir()
        monkeypatch.setenv("PATH", f"{spaced_hash_venv / 'bin'}{os.pathsep}{base_path}")
        res_spaced = harness_onboard.onboard("pi", project_dir=proj_spaced, hooks=False)
        assert res_spaced.ok, res_spaced.verdict.line() if res_spaced.verdict else "no verdict"
        assert (proj_spaced / "AGENTS.md").exists()

        # 2a. `uv venv --relocatable` wrapper verifies OK when dirname/realpath are on PATH.
        reloc_venv = _make_venv("reloc-venv")
        reloc_launcher = reloc_venv / "bin" / "tortoise-mcp-bridge"
        reloc_launcher.write_text(
            "#!/bin/sh\n"
            "'''exec' \"$(dirname -- \"$(realpath -- \"$0\")\")\"/'python' \"$0\" \"$@\"\n"
            "' '''\n"
            + launcher_body,
            encoding="utf-8",
        )
        reloc_launcher.chmod(0o755)
        proj_reloc = tmp_path / "proj-reloc"
        proj_reloc.mkdir()
        (proj_reloc / ".git").mkdir()
        monkeypatch.setenv("PATH", f"{reloc_venv / 'bin'}{os.pathsep}{base_path}")
        res_reloc = harness_onboard.onboard("pi", project_dir=proj_reloc, hooks=False)
        assert res_reloc.ok, res_reloc.verdict.line() if res_reloc.verdict else "no verdict"
        assert (proj_reloc / "AGENTS.md").exists()

        # 2b. Missing `dirname`/`realpath` on child PATH -> `command-missing`, no AGENTS.md.
        proj_no_helpers = tmp_path / "proj-reloc-no-helpers"
        proj_no_helpers.mkdir()
        (proj_no_helpers / ".git").mkdir()
        monkeypatch.setenv("PATH", str(reloc_venv / "bin"))
        res_missing = harness_onboard.onboard("pi", project_dir=proj_no_helpers, hooks=False)
        assert not res_missing.ok
        assert res_missing.verdict is not None
        assert res_missing.verdict.status == mcp_selfcheck.COMMAND_MISSING, res_missing.verdict.line()
        assert not (proj_no_helpers / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def _synthetic_pe_with_rcdata(resources: dict[str, bytes]) -> bytes:
    """Build a minimal PE32+ with named RT_RCDATA resources (uv trampoline layout)."""
    import struct

    items = list(resources.items())
    section = bytearray()
    root_off = 0
    section += b"\x00" * 24
    type_off = len(section)
    section += b"\x00" * (16 + len(items) * 8)
    lang_offs = []
    de_offs = []
    for _item in items:
        lang_offs.append(len(section))
        section += b"\x00" * 24
        de_offs.append(len(section))
        section += b"\x00" * 16
    name_offs = []
    for name, _data in items:
        name_offs.append(len(section))
        section += struct.pack("<H", len(name)) + name.encode("utf-16le")
    data_offs = []
    for _name, data in items:
        data_offs.append(len(section))
        section += data

    struct.pack_into("<HH", section, root_off + 12, 0, 1)
    struct.pack_into("<II", section, root_off + 16, 10, 0x80000000 | type_off)
    struct.pack_into("<HH", section, type_off + 12, len(items), 0)
    for i, (_name, data) in enumerate(items):
        struct.pack_into("<HH", section, lang_offs[i] + 12, 0, 1)
        struct.pack_into("<II", section, type_off + 16 + i * 8,
                         0x80000000 | name_offs[i], 0x80000000 | lang_offs[i])
        struct.pack_into("<II", section, lang_offs[i] + 16, 0, de_offs[i])
        struct.pack_into("<IIII", section, de_offs[i],
                         0x1000 + data_offs[i], len(data), 0, 0)

    pe_off = 0x40
    opt_size = 240
    raw_ptr = 0x200
    dos = bytearray(0x40)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, pe_off)
    pe = bytearray(b"PE\x00\x00")
    pe += struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, opt_size, 0x22E)
    opt = bytearray(opt_size)
    struct.pack_into("<H", opt, 0, 0x20B)
    struct.pack_into("<II", opt, 112 + 2 * 8, 0x1000, len(section))
    pe += opt
    sec = bytearray(40)
    sec[0:6] = b".rsrc\x00"
    struct.pack_into("<IIII", sec, 8, len(section), 0x1000, len(section), raw_ptr)
    pe += sec
    return bytes(dos) + bytes(pe) + b"\x00" * (raw_ptr - len(dos) - len(pe)) + bytes(section)


def test_deep_launcher_body_and_legacy_m_entry_point(project, tmp_path):
    """#17674 R9: deep AST bodies abstain safely; legacy `-m` checks callable main."""
    deep = project / "deep" / "tortoise-mcp-bridge"
    deep.parent.mkdir()
    deep.write_text(
        f"#!{sys.executable}\n" + "x = a" + ".b" * 200000 + "\n",
        encoding="utf-8",
    )
    deep.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": str(deep),
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_deep = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_deep.status == mcp_selfcheck.RESOLVES_UNPROBED, v_deep.line()

    pkg = tmp_path / "pkg"
    (pkg / "tortoise").mkdir(parents=True)
    (pkg / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "tortoise" / "mcp_bridge.py").write_text("main = 123\n", encoding="utf-8")
    _write_config(project, {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "tortoise.mcp_bridge"],
        "env": {"PYTHONPATH": str(pkg),
                "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    v_main = mcp_selfcheck.classify("pi", project_dir=project)
    assert v_main.status == mcp_selfcheck.SERVER_ERROR, v_main.line()
    assert "not callable" in v_main.detail, v_main.detail


def test_uv_trampoline_windows_launcher_resources_verified(
        project, tmp_path, monkeypatch):
    """#17674 R9: uv Windows trampoline PE resources (UV_PYTHON_PATH/UV_SCRIPT_DATA) verify."""
    import io
    import zipfile

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("__main__.py",
                    "from tortoise.mcp_bridge import main\nmain()\n")
    exe = tmp_path / "uv-tramp" / "tortoise-mcp-bridge.exe"
    exe.parent.mkdir()
    exe.write_bytes(_synthetic_pe_with_rcdata({
        "UV_TRAMPOLINE_KIND": b"\x01",
        "UV_PYTHON_PATH": str(sys.executable).encode(),
        "UV_SCRIPT_DATA": zip_buf.getvalue(),
    }))
    exe.chmod(0o755)

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")
        res = harness_onboard.onboard(
            "pi", project_dir=project, python=str(exe), hooks=False
        )
        assert res.ok, res.verdict.line() if res.verdict else "no verdict"
        assert (project / "AGENTS.md").exists()

        # A non-Python UV_PYTHON_PATH must abstain, not probe vacuously.
        not_py = tmp_path / "not-python"
        not_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        not_py.chmod(0o755)
        bad = tmp_path / "uv-tramp-bad" / "tortoise-mcp-bridge.exe"
        bad.parent.mkdir()
        bad.write_bytes(_synthetic_pe_with_rcdata({
            "UV_TRAMPOLINE_KIND": b"\x01",
            "UV_PYTHON_PATH": str(not_py).encode(),
            "UV_SCRIPT_DATA": zip_buf.getvalue(),
        }))
        bad.chmod(0o755)
        assert mcp_selfcheck._embedded_exe_shebang(bad) is None
    finally:
        server.shutdown()
        server.server_close()


def test_pip_double_quoted_dollar_abstains_while_uv_single_quoted_dollar_verifies_ok(
        project, tmp_path, monkeypatch):
    """#17674 R10: double-quoted `$2026` expands in `/bin/sh` -> abstain; single-quoted literal -> OK."""
    import os
    import venv

    launcher_body = (
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )
    venv_dir = tmp_path / "Project $2026"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    site_pkgs = next(venv_dir.glob("lib/python*/site-packages"))
    (site_pkgs / "tortoise").mkdir()
    (site_pkgs / "tortoise" / "__init__.py").write_text("", encoding="utf-8")
    (site_pkgs / "tortoise" / "mcp_bridge.py").write_text(
        "def main():\n    return 0\n", encoding="utf-8"
    )
    venv_py = venv_dir / "bin" / "python"

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")
        base_path = os.environ.get("PATH", "")

        # 1. pip-style double-quoted path with `$2026` expands `$2` in `/bin/sh` -> abstain.
        pip_bin = tmp_path / "pip-dollar-bin"
        pip_bin.mkdir()
        pip_launcher = pip_bin / "tortoise-mcp-bridge"
        pip_launcher.write_text(
            f"#!/bin/sh\n'''exec' \"{venv_py}\" \"$0\" \"$@\"\n' '''\n{launcher_body}",
            encoding="utf-8",
        )
        pip_launcher.chmod(0o755)
        monkeypatch.setenv("PATH", f"{pip_bin}{os.pathsep}{base_path}")
        res_pip = harness_onboard.onboard("pi", project_dir=project, hooks=False)
        assert not res_pip.ok
        assert res_pip.verdict is not None
        assert res_pip.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, res_pip.verdict.line()
        assert not (project / "AGENTS.md").exists()

        # 2. uv-style single-quoted path with `$2026` is literal in `/bin/sh` -> OK + AGENTS.md.
        uv_bin = tmp_path / "uv-dollar-bin"
        uv_bin.mkdir()
        uv_launcher = uv_bin / "tortoise-mcp-bridge"
        uv_launcher.write_text(
            f"#!/bin/sh\n'''exec' '{venv_py}' \"$0\" \"$@\"\n' '''\n{launcher_body}",
            encoding="utf-8",
        )
        uv_launcher.chmod(0o755)
        proj_uv = tmp_path / "proj-uv-dollar"
        proj_uv.mkdir()
        (proj_uv / ".git").mkdir()
        monkeypatch.setenv("PATH", f"{uv_bin}{os.pathsep}{base_path}")
        res_uv = harness_onboard.onboard("pi", project_dir=proj_uv, hooks=False)
        assert res_uv.ok, res_uv.verdict.line() if res_uv.verdict else "no verdict"
        assert (proj_uv / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_corrupt_pe_zip_central_directory_abstains(project, tmp_path):
    """#17674: corrupt ZIP central directory/deflate errors abstain instead of crashing."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("__main__.py",
                    "from tortoise.mcp_bridge import main\nmain()\n")
    corrupt = bytearray(buf.getvalue())
    corrupt[157] ^= 0xFF
    header = (b"MZ\x90\x00" + b"\x00" * 64 + b'#!"'
              + str(sys.executable).encode() + b'"\n')
    exe = project / "tortoise-mcp-bridge.exe"
    exe.write_bytes(header + bytes(corrupt))
    exe.chmod(0o755)
    _write_config(project, {
        "type": "stdio",
        "command": str(exe),
        "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"},
    })
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()


def test_unverified_python_alias_and_compile_time_syntax_error_launchers_abstain(
        project, tmp_path, monkeypatch):
    """#17674 R11: non-probed `-m` interpreter alias and compile-time SyntaxError launchers abstain."""
    import io
    import venv
    import zipfile

    empty_venv = tmp_path / "empty-venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(empty_venv)
    empty_py = empty_venv / "bin" / "python"
    alias_py = empty_venv / "bin" / "python-3.12"
    alias_py.symlink_to("python")

    bad_body = (
        "return\n"
        "import sys\n"
        "from tortoise.mcp_bridge import main\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(main())\n"
    )
    bad_script = tmp_path / "bad-return" / "tortoise-mcp-bridge"
    bad_script.parent.mkdir()
    bad_script.write_text(f"#!{sys.executable}\n{bad_body}", encoding="utf-8")
    bad_script.chmod(0o755)

    bad_zip = io.BytesIO()
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("__main__.py", "return\nfrom tortoise.mcp_bridge import main\nmain()\n")
    bad_pe = tmp_path / "bad-pe-return" / "tortoise-mcp-bridge.exe"
    bad_pe.parent.mkdir()
    bad_pe.write_bytes(_synthetic_pe_with_rcdata({
        "UV_TRAMPOLINE_KIND": b"\x01",
        "UV_PYTHON_PATH": str(sys.executable).encode(),
        "UV_SCRIPT_DATA": bad_zip.getvalue(),
    }))
    bad_pe.chmod(0o755)

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TORTOISE_MCP_URL",
                           f"http://127.0.0.1:{server.server_port}/mcp")
        monkeypatch.setenv("TORTOISE_API_KEY", "tt_x-17674")

        # 1a. Control: standard `python` basename is probed -> python-lacks-tortoise (1).
        res_std = harness_onboard.onboard(
            "pi", project_dir=project, python=str(empty_py), hooks=False
        )
        assert not res_std.ok
        assert res_std.verdict is not None
        assert res_std.verdict.status == mcp_selfcheck.PYTHON_LACKS_TORTOISE, res_std.verdict.line()
        assert not (project / "AGENTS.md").exists()

        # 1b. Non-matching alias `python-3.12` is not probed -> must abstain (3), never OK.
        res_alias = harness_onboard.onboard(
            "pi", project_dir=project, python=str(alias_py), hooks=False
        )
        assert not res_alias.ok
        assert res_alias.verdict is not None
        assert res_alias.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, res_alias.verdict.line()
        assert res_alias.verdict.exit_code == 3
        assert not (project / "AGENTS.md").exists()

        # 2a. POSIX script with top-level `return` (compile-time SyntaxError) -> abstain (3).
        res_ret = harness_onboard.onboard(
            "pi", project_dir=project, python=str(bad_script), hooks=False
        )
        assert not res_ret.ok
        assert res_ret.verdict is not None
        assert res_ret.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, res_ret.verdict.line()
        assert not (project / "AGENTS.md").exists()

        # 2b. uv Windows PE trampoline with top-level `return` in `__main__.py` -> abstain (3).
        res_pe = harness_onboard.onboard(
            "pi", project_dir=project, python=str(bad_pe), hooks=False
        )
        assert not res_pe.ok
        assert res_pe.verdict is not None
        assert res_pe.verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, res_pe.verdict.line()
        assert not (project / "AGENTS.md").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_overlong_or_unterminated_shebang_lines_abstain(project, tmp_path):
    """#17674: overlong wrapper line 2 and kernel-overlong direct `#!` lines abstain."""
    body = "from tortoise.mcp_bridge import main\nmain()\n"
    wrapper = tmp_path / "long-wrap" / "tortoise-mcp-bridge"
    wrapper.parent.mkdir()
    prefix = f"'''exec' \"{sys.executable}\" \"$0\" \"$@\"".encode()
    wrapper.write_bytes(
        b"#!/bin/sh\n" + prefix + b" " * (4097 - len(prefix)) + b'"\n'
        + b"' '''\n" + body.encode()
    )
    wrapper.chmod(0o755)
    assert mcp_selfcheck._shebang_python(str(wrapper)) is None

    long_dir = tmp_path / ("a" * 120) / ("b" * 120)
    long_dir.mkdir(parents=True)
    long_py = long_dir / "python"
    long_py.symlink_to(sys.executable)
    script = long_dir / "tortoise-mcp-bridge"
    script.write_text(f"#!{long_py}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    result = mcp_selfcheck._shebang_python(str(script))
    if sys.platform == "darwin":
        assert result is not None
    else:
        assert result is None
