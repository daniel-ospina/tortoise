"""#2120 — the OpenClaw two-way seam (`tortoise/openclaw-plugin/`).

The seam is a native OpenClaw PLUGIN, not a shell hook: OpenClaw's per-turn
surface is the in-process `before_prompt_build` hook (returns
``{prependContext}``) and its capture surface is the ``llm_output``
observation.  The `docs/research/2026-09-01-gbrain-learnings/platform-seams.md`
row that named ``~/.openclaw/*.claw`` + ``handle_AgentRequest`` described a
contract that does not exist anywhere in ``openclaw/openclaw``; these tests pin
the VERIFIED contract instead, and pin the correction itself so the fabricated
one cannot come back.

What is graded here:

* the shipped artifact — the manifest OpenClaw validates before loading code,
  the entry ``package.json#openclaw.extensions`` declares, and the version
  marker ``tortoise session verify`` / ``doctor`` read;
* the installer — into a temp HOME, dry-run first, idempotent, with the
  ownership / deny / malformed-config refusals;
* the capture half — the spool contract the plugin writes and
  ``parse_openclaw`` reads, pinned from BOTH sides (this file and the plugin's
  own ``node --test`` suite, which is executed when Node >= 22.18 is present);
* the packaging — every shipped plugin file is matched by a package-data
  pattern, so a wheel install ships a plugin OpenClaw can load;
* the hosted leg's request body — emitted by the shipped `runHosted` under a
  stubbed `fetch` and validated by the server's own `VolunteerContextRequest`,
  so a drift is a red test rather than a silent 422 in a user's turn.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tortoise import capture_install, hook_install
from tortoise.capture_install import install_capture, openclaw_home
from tortoise.session_import import PARSERS, parse_openclaw, parse_transcript

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "tortoise" / "openclaw-plugin"
ENTRY = PLUGIN_DIR / "index.mjs"
MANIFEST = PLUGIN_DIR / "openclaw.plugin.json"
PACKAGE = PLUGIN_DIR / "package.json"
NODE_TEST = PLUGIN_DIR / "index.test.mjs"

#: The exact in-repo artifact path the seam map declares (and the dashboard's
#: `HARNESS_CAPTURE_SEAM` mirrors — pinned by
#: ``tests/test_capture_install.py::test_capture_seam_matches_the_dashboard_seam_map_and_timeout``).
SEAM_ARTIFACT = "tortoise/openclaw-plugin/index.mjs"

#: The plugin's own test suite needs the .mjs loader, which is unconditional on
#: modern Node (>= 22.18 enables type stripping + module detection by default).
_NODE_MIN = (22, 18)


def _node_version() -> tuple[int, int] | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True,
                             timeout=30, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


# ── the shipped artifact ────────────────────────────────────────────────


def _src() -> str:
    return ENTRY.read_text(encoding="utf-8")


def test_entry_carries_exactly_one_version_marker():
    """The version contract reads ``index.mjs`` — so it must declare ONE
    column-0 marker, and ``contract_version_for`` must read it back."""
    assert ENTRY.is_file(), f"seam artifact missing: {ENTRY}"
    assert hook_install.count_canonical_markers(ENTRY) == 1, (
        "index.mjs must declare exactly one `// tortoise-hook-version: N` line — "
        "the detector reads the FIRST match and a second marker is drift")
    shipped = hook_install.contract_version_for("openclaw")
    assert isinstance(shipped, int) and shipped >= 1, (
        f"the shipped OpenClaw seam declares no readable generation: {shipped}")
    assert hook_install.ARTIFACT_CONTRACTS["openclaw"].source == ENTRY


def test_manifest_is_a_valid_native_openclaw_manifest():
    """OpenClaw reads `openclaw.plugin.json` BEFORE loading plugin code and
    treats a missing/invalid manifest as a plugin error — so the id and the
    config schema are the install contract, not documentation."""
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert doc["id"] == capture_install.OPENCLAW_PLUGIN_DIRNAME, (
        "the manifest id and the install directory name are one identity in "
        "OpenClaw — a mismatch leaves `plugins.entries.<id>` pointing at a "
        "plugin that never loads")
    schema = doc["configSchema"]
    assert schema["type"] == "object"
    # `additionalProperties: false` is the file's own contract: a typo'd config
    # key is rejected at validate time instead of silently ignored at runtime.
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) >= {
        "apiUrl", "apiKey", "command", "timeoutMs", "capture"}


def test_package_json_declares_the_entry_the_installer_writes():
    """`openclaw.plugin.json` carries no runtime entrypoint — OpenClaw reads
    that from ``package.json#openclaw.extensions``, which must stay inside the
    plugin directory and name the file the version contract grades."""
    doc = json.loads(PACKAGE.read_text(encoding="utf-8"))
    entries = doc["openclaw"]["extensions"]
    assert entries == [f"./{ENTRY.name}"], (
        f"package.json#openclaw.extensions must declare the shipped entry "
        f"(got {entries!r}, expected ['./{ENTRY.name}'])")
    assert doc["type"] == "module", "the entry is ESM (`export default`)"


def _fabricated_mentions_are_corrections(text: str, doc: str) -> None:
    """A seam doc may NAME the fabricated contract only while correcting it.

    The correction has to be able to say what was wrong (that is the whole
    point of the record), so "the string is absent" is the wrong check — the
    check is that no line presents it as the contract.  A line mentioning the
    fabricated symbols must carry a correction marker in the same line.
    """
    markers = re.compile(
        r"\b(no|not|never|wrong|absent|fabricat|correct|does not exist)\b",
        re.IGNORECASE)
    # Paragraphs, not lines: prose wraps, and a wrapped sentence that ends
    # "…does not exist" on the next line is still a correction.
    for block in re.split(r"\n\s*\n", text):
        if "handle_AgentRequest" not in block and ".claw" not in block:
            continue
        assert markers.search(block), (
            "a seam doc names the fabricated OpenClaw contract without "
            "marking it as corrected — the next reader would implement it: "
            f"{block.strip()[:160]!r}")


def test_plugin_registers_the_verified_hooks_and_no_fabricated_contract():
    """The VERIFIED contract: `before_prompt_build` → `prependContext` for the
    per-turn injection, `llm_output` for capture. The fabricated
    `~/.openclaw/*.claw` / `handle_AgentRequest` pair must never be presented
    as the contract — it was a research-doc error, and its return would
    re-break the seam."""
    src = _src()
    assert 'api.on("before_prompt_build"' in src
    assert "prependContext" in src
    assert 'api.on("llm_output"' in src
    assert "assistantTexts" in src
    assert 'API.on("before_prompt_build"' not in src
    _fabricated_mentions_are_corrections(src, ENTRY.name)


def test_fail_open_contract_is_explicit():
    """Content fail-open is the seam's contract (#2120 targets: a failed reflex
    never breaks the turn). Every hook body is wrapped and returns nothing on
    failure; nothing in the entry throws into the host."""
    src = _src()
    inject = src.index('api.on("before_prompt_build"')
    capture = src.index('api.on("llm_output"')
    inject_body = src[inject:capture]
    capture_body = src[capture:]
    assert "try {" in inject_body and "catch" in inject_body, (
        "the inject body must be wrapped — an unwrapped raise escapes into "
        "the agent turn")
    assert "return undefined" in inject_body, (
        "the inject body must return nothing rather than rethrow")
    assert "try {" in capture_body and "catch" in capture_body, (
        "the capture body must be wrapped — a spool write failure must not "
        "break the turn")


_LOCAL_FAILURE_DRIVER = """
const entry = await import(process.env.TORTOISE_ENTRY_URL);
const handlers = {};
const api = {
  config: { command: process.env.TORTOISE_COMMAND, timeoutMs: 50 },
  on(name, fn) { handlers[name] = fn; },
};
entry.default(api);
const res = await handlers.before_prompt_build(
  { prompt: "hi" },
  { trigger: "user", sessionKey: "crumb-session" },
);
console.log(JSON.stringify({ prependContext: res?.prependContext ?? null }));
"""


@pytest.mark.skipif(
    _node_version() is None or _node_version() < _NODE_MIN,
    reason="node >= 22.18 required for the .mjs loader")
def test_local_reflex_timeout_leaves_install_inert_breadcrumb_at_the_shared_slot(tmp_path):
    """A timed-out local `command` reflex must leave #4314 evidence, not
    silence, at the slot the Python derivation names
    (`hook_install.breadcrumb_name`)."""
    node = shutil.which("node")
    home = tmp_path / "home"
    home.mkdir()
    slow = tmp_path / "slow-tortoise"
    slow.write_text("#!/bin/sh\nexec sleep 5\n")
    slow.chmod(0o755)
    driver = tmp_path / "local-failure.mjs"
    driver.write_text(_LOCAL_FAILURE_DRIVER)
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_IMPORT_RECEIPT_DIR": "",
        "TORTOISE_COMMAND": str(slow),
        "TORTOISE_ENTRY_URL": ENTRY.as_uri(),
    }
    proc = subprocess.run(
        [node, str(driver)], capture_output=True, text=True, timeout=120,
        env=env, cwd=str(tmp_path))
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert json.loads(proc.stdout) == {"prependContext": None}, (
        "a failed reflex must still be fail-open")
    crumb = (home / ".tortoise" / "capture-errors"
             / hook_install.breadcrumb_name(
                 "openclaw", hook_install.KIND_INSTALL_INERT))
    assert crumb.is_file(), f"no install-inert breadcrumb at {crumb}"
    record = json.loads(crumb.read_text(encoding="utf-8"))
    assert record["kind"] == "install-inert"
    assert record["harness"] == "openclaw"
    assert "timed out after 50 ms" in record["detail"]


# ── install layout ─────────────────────────────────────────────────────


def test_openclaw_home_is_the_plugin_directory_and_honours_state_dir(monkeypatch, tmp_path):
    home = tmp_path / "home"
    assert openclaw_home(home) == (home / ".openclaw" / "extensions"
                                  / capture_install.OPENCLAW_PLUGIN_DIRNAME)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    assert openclaw_home(home) == (tmp_path / "state" / "extensions"
                                  / capture_install.OPENCLAW_PLUGIN_DIRNAME), (
        "OPENCLAW_STATE_DIR relocates the whole state tree — an install that "
        "ignored it would write where OpenClaw never looks and report success")


def test_seam_target_remedy_reads_the_openclaw_state_dir_guard(tmp_path):
    """`assert_seam_target` is exported for the whole artifact REGISTRY, so its
    remedy must derive the harness's OWN guard root.

    #10241 review cycle 6: the refusal was computed with Pi's root (`$HOME`)
    for every harness, while `_install_openclaw` guards the OpenClaw STATE
    directory.  The two differ exactly for the ordinary shape "I linked the
    installed plugin at the copy in my repo" — the target sits under `$HOME`
    but outside `~/.openclaw` — so the message promised a
    `tortoise install openclaw` the installer REFUSES.  That is #5351's defect
    ("the other one recommends a command that fails") re-introduced for the
    sibling harness, and it is latent today only because nothing wires the
    assertion for OpenClaw yet; the body says the helper "works for it", which
    is what the next lane will rely on.

    Mutation: pass `Path(home)` / `label="install home"` to `_symlink_escape`
    instead of `_install_guard(harness, home)` — the in-`$HOME` leaf is then
    accepted, `refused` is `""`, and both the sentence and the label go RED.

    SCOPE: this fixture covers the ENTRY leaf, which is what the remedy models.
    `_install_openclaw` also guards `openclaw.json`, so a shape whose settings
    file escapes the state dir is refused while this message says nothing about
    it — latent, tracked as the settings half of #10332 (the `_install_guard`
    docstring records the same limitation next to the code).
    """
    home = tmp_path / "home"
    plugin_dir = openclaw_home(home)
    plugin_dir.mkdir(parents=True)
    # Under $HOME, OUTSIDE the state directory.
    repo_copy = home / "my-repo" / capture_install.OPENCLAW_ENTRY_NAME
    repo_copy.parent.mkdir(parents=True)
    expected = hook_install.read_hook_version(
        hook_install.ARTIFACT_CONTRACTS["openclaw"].source)
    newer = (expected + 1) if expected else 9999
    repo_copy.write_bytes(
        f"// tortoise-hook-version: {newer}\n"
        "// tortoise session capture from a newer CLI\n".encode())
    (plugin_dir / capture_install.OPENCLAW_ENTRY_NAME).symlink_to(repo_copy)

    # The PREMISE, from the installer itself rather than from this test's
    # reading of the guard: this shape is refused.
    refusal = install_capture("openclaw", home=home, dry_run=True)
    assert not refusal.ok, "the OpenClaw installer accepted the link"
    assert "OpenClaw state dir" in (refusal.error or ""), refusal.error

    msg = capture_install.assert_seam_target("openclaw", home=home)

    assert msg, "a NEWER plugin linked outside the state dir passed"
    assert "NEWER" in msg, msg
    assert "cannot reach it as things stand" in msg, (
        "the remedy promised an install the installer refuses: " + msg)
    assert "OpenClaw state dir" in msg, msg


def test_capture_seam_declares_the_shipped_entry():
    assert capture_install.CAPTURE_SEAM["openclaw"] == SEAM_ARTIFACT
    assert (REPO_ROOT / SEAM_ARTIFACT).is_file()
    assert "openclaw" in hook_install.ARTIFACT_CONTRACTS
    assert "openclaw" not in hook_install.HARNESS_LAYOUTS, (
        "the seam is a plugin, not a shell hook — claiming a layout would make "
        "every layout consumer act on paths that do not exist")


# ── the installer ──────────────────────────────────────────────────────


def _installed_files(home: Path) -> set[str]:
    root = openclaw_home(home)
    return {p.name for p in root.iterdir()} if root.is_dir() else set()


def test_dry_run_writes_nothing(tmp_path):
    home = tmp_path / "home"
    res = install_capture("openclaw", home=home, dry_run=True)
    assert res.ok, res.error
    assert res.changed
    assert not (home / ".openclaw").exists(), "a dry run wrote to disk"
    assert any("[dry-run]" in a for a in res.actions)


def test_install_writes_the_plugin_and_enables_it(tmp_path):
    home = tmp_path / "home"
    res = install_capture("openclaw", home=home)
    assert res.ok, res.error
    assert res.changed
    shipped = {p.name for p in PLUGIN_DIR.iterdir() if p.is_file()}
    assert _installed_files(home) == shipped - {NODE_TEST.name}, (
        "the installer must copy EVERY shipped plugin file (a forgotten file "
        "is a plugin OpenClaw cannot load) and must NOT ship the test suite")
    state = json.loads((home / ".openclaw" / "openclaw.json").read_text())
    assert state["plugins"]["entries"]["tortoise"]["enabled"] is True, (
        "discovered is not loaded — the install must enable the plugin")
    # the installed copy is what the version contract grades
    root = openclaw_home(home)
    findings = hook_install.detect_artifact_install(root, "openclaw")
    assert [f for f in findings if f.blocking] == [], findings


def test_install_is_idempotent_and_keeps_foreign_config(tmp_path):
    home = tmp_path / "home"
    settings = home / ".openclaw" / "openclaw.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "plugins": {"entries": {"other": {"enabled": True, "config": {"x": 1}}}},
        "unrelated": {"keep": "me"},
    }))
    first = install_capture("openclaw", home=home)
    assert first.ok, first.error
    second = install_capture("openclaw", home=home)
    assert second.ok, second.error
    assert second.changed is False, "a re-run rewrote the install"
    assert second.actions == ()
    state = json.loads(settings.read_text())
    assert state["unrelated"] == {"keep": "me"}
    assert state["plugins"]["entries"]["other"] == {
        "enabled": True, "config": {"x": 1}}, (
        "another plugin's entry was clobbered")


def test_upgrade_backs_up_a_differing_our_file(tmp_path):
    home = tmp_path / "home"
    assert install_capture("openclaw", home=home).ok
    entry = openclaw_home(home) / capture_install.OPENCLAW_ENTRY_NAME
    entry.write_text("// tortoise-hook-version: 0\n// stale\n")
    res = install_capture("openclaw", home=home)
    assert res.ok, res.error
    assert res.changed
    backups = list(entry.parent.glob(f"{entry.name}.bak*"))
    assert len(backups) == 1, res.actions
    assert "stale" in backups[0].read_text(), "the previous copy was not preserved"
    assert entry.read_text() == ENTRY.read_text()


def test_foreign_entry_is_refused(tmp_path):
    home = tmp_path / "home"
    entry = openclaw_home(home) / capture_install.OPENCLAW_ENTRY_NAME
    entry.parent.mkdir(parents=True)
    entry.write_text("export default function someoneElsesPlugin() {}\n")
    res = install_capture("openclaw", home=home)
    assert not res.ok
    assert "does not look like a Tortoise artifact" in res.error
    assert entry.read_text().startswith("export default function someoneElse")


def test_plugins_deny_is_authoritative_and_refused(tmp_path):
    """OpenClaw treats a `plugins.deny` entry as authoritative: it will not
    load the plugin however we write `enabled`. Writing it anyway would install
    an inert plugin and report success (#4314 class), so the installer refuses
    and names the fix."""
    home = tmp_path / "home"
    settings = home / ".openclaw" / "openclaw.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"plugins": {"deny": ["tortoise"]}}))
    res = install_capture("openclaw", home=home)
    assert not res.ok
    assert "plugins.deny" in res.error and "openclaw.json" in res.error
    assert json.loads(settings.read_text()) == {"plugins": {"deny": ["tortoise"]}}
    assert not openclaw_home(home).exists(), "the refusal still wrote the plugin"


def test_restrictive_allow_list_is_widened_and_reported(tmp_path):
    """A restrictive `plugins.allow` without `tortoise` is the other silent
    inert path: discovered, configured, never loaded."""
    home = tmp_path / "home"
    settings = home / ".openclaw" / "openclaw.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"plugins": {"allow": ["other"]}}))
    res = install_capture("openclaw", home=home)
    assert res.ok, res.error
    state = json.loads(settings.read_text())
    assert state["plugins"]["allow"] == ["other", "tortoise"]
    assert any("plugins.allow" in a for a in res.actions), (
        "widening an access list must be REPORTED, never silent")


def test_malformed_config_is_refused_not_clobbered(tmp_path):
    home = tmp_path / "home"
    settings = home / ".openclaw" / "openclaw.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{not json")
    res = install_capture("openclaw", home=home)
    assert not res.ok
    assert "not valid JSON" in res.error
    assert settings.read_text() == "{not json"


def test_symlinked_plugin_root_is_refused(tmp_path):
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / ".openclaw" / "extensions").mkdir(parents=True)
    (home / ".openclaw" / "extensions" / "tortoise").symlink_to(elsewhere)
    res = install_capture("openclaw", home=home)
    assert not res.ok, "an install through a symlinked root was accepted"
    assert "symlink" in res.error
    assert list(elsewhere.iterdir()) == [], "bytes landed outside the home"


def test_unknown_harness_still_refuses(tmp_path):
    res = install_capture("nope", home=tmp_path)
    assert not res.ok
    assert "no capture seam" in res.error


# ── the capture spool contract (both languages) ───────────────────────


def test_spool_round_trip_groups_sessions_and_orders_by_ts(tmp_path):
    """The plugin writes one file per session, but the spool is append-only and
    a merged/appended file must still degrade HONESTLY: the parser groups by
    session (first-seen order) and orders within each group by ``ts``."""
    spool = tmp_path / "turns.jsonl"
    spool.write_text("\n".join([
        '{"session_key":"b","role":"user","text":"b1","ts":"2026-10-11T10:00:02Z"}',
        '{"session_key":"a","role":"user","text":"a1","ts":"2026-10-11T10:00:01Z"}',
        '{"session_key":"b","role":"assistant","text":"b2","ts":"2026-10-11T10:00:03Z"}',
        '{"session_key":"a","role":"assistant","text":"a2","ts":"2026-10-11T10:00:04Z"}',
        "",  # blank line
        "not json at all",
        '{"role":"system","text":"dropped — not a kept role"}',
        '{"session_key":"a","role":"user","text":"   "}',
        '["not", "an", "object"]',
    ]) + "\n")
    assert parse_openclaw(spool) == [
        {"role": "user", "content": "b1"},
        {"role": "assistant", "content": "b2"},
        {"role": "user", "content": "a1"},
        {"role": "assistant", "content": "a2"},
    ]
    # registered, and reachable through the dispatcher `sessions import` uses
    assert PARSERS["openclaw"] is parse_openclaw
    assert parse_transcript(spool, "openclaw") == parse_openclaw(spool)


def test_spool_falls_back_to_session_id_and_tolerates_a_missing_file(tmp_path):
    spool = tmp_path / "turns.jsonl"
    spool.write_text('{"session_id":"s1","role":"user","text":"hi"}\n')
    assert parse_openclaw(spool) == [{"role": "user", "content": "hi"}]
    assert parse_openclaw(tmp_path / "absent.jsonl") == []


def test_empty_spool_parses_to_no_turns(tmp_path):
    spool = tmp_path / "turns.jsonl"
    spool.write_text("")
    assert parse_openclaw(spool) == []


# ── the plugin's own behavioural suite ─────────────────────────────────


@pytest.mark.skipif(
    _node_version() is None or _node_version() < _NODE_MIN,
    reason="node >= 22.18 required for the .mjs test runner (esm + node:test)")
def test_plugin_suite_passes():
    """Runs the REAL handlers the installed plugin registers (into a temp
    state dir): the reflex block becomes ``prependContext``, a broken reflex
    injects nothing, and the captured turn lands in the spool."""
    node = shutil.which("node")
    with tempfile.TemporaryDirectory() as tmp:
        # The plugin and the node suite both read …_SPOOL_DIR (a DIRECTORY). The
        # previous name read by nothing, so the comment's promise of a temp
        # state dir was delivered only by the node test's own override.
        env = {**os.environ, "TORTOISE_OPENCLAW_SPOOL_DIR": str(Path(tmp))}
        proc = subprocess.run(
            [node, "--test", str(NODE_TEST)],
            capture_output=True, text=True, timeout=300, env=env,
            cwd=str(PLUGIN_DIR))
    assert proc.returncode == 0, (
        f"the seam's own suite failed:\n{proc.stdout}\n{proc.stderr}")


# ── packaging ──────────────────────────────────────────────────────────


def test_package_data_ships_every_plugin_file():
    """A wheel install resolves the plugin from the PACKAGE directory — a file
    missing from package-data fails the install on the user's machine, not in
    CI."""
    import tomllib
    with open(REPO_ROOT / "pyproject.toml", "rb") as fh:
        data = tomllib.load(fh)
    patterns = data["tool"]["setuptools"]["package-data"]["tortoise"]
    import fnmatch
    for path in sorted(PLUGIN_DIR.iterdir()):
        if not path.is_file() or path.name == NODE_TEST.name:
            continue
        rel = f"openclaw-plugin/{path.name}"
        assert any(fnmatch.fnmatch(rel, p) for p in patterns), (
            f"{rel} is not matched by any package-data pattern {patterns} — a "
            "wheel install would ship an incomplete plugin")


def test_no_fabricated_contract_survives_in_the_seam_docs():
    """The re-measured contract lives in the shipped README and the research
    matrix; the fabricated one may only appear inside a correction, never as
    the contract — otherwise the next lane re-implements it."""
    for doc in (PLUGIN_DIR / "README.md",
                REPO_ROOT / "docs/research/2026-09-01-gbrain-learnings/platform-seams.md"):
        text = doc.read_text(encoding="utf-8")
        _fabricated_mentions_are_corrections(text, doc.name)
        assert "before_prompt_build" in text, (
            f"{doc.name} must state the VERIFIED per-turn hook")


def test_cli_install_openclaw_end_to_end(tmp_path):
    """`tortoise install openclaw` — the agent-first onboarding surface the
    issue mandates (`tortoise install openclaw`, not a docs page)."""
    env = {**os.environ, "HOME": str(tmp_path), "TORTOISE_CAPTURE": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "openclaw"],
        capture_output=True, text=True, timeout=300, env=env, cwd=str(REPO_ROOT))
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    root = openclaw_home(tmp_path)
    assert (root / capture_install.OPENCLAW_ENTRY_NAME).is_file()
    assert "Gateway startup" in proc.stdout, (
        "an install the gateway will not load until restart must say so, or a "
        "fail-open seam reads as inert")
    # ...and re-running reports the no-op instead of a fabricated install
    again = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "openclaw"],
        capture_output=True, text=True, timeout=300, env=env, cwd=str(REPO_ROOT))
    assert again.returncode == 0
    assert "already installed — nothing to do" in again.stdout


def test_install_guidance_names_the_per_session_spool(tmp_path):
    """The install surface must name the actual spool AND the per-file import
    loop: a printed success over a spool nobody files is the #3808 R13 class,
    and `sessions import` takes ONE session per invocation."""
    env = {**os.environ, "HOME": str(tmp_path), "TORTOISE_CAPTURE": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "openclaw"],
        capture_output=True, text=True, timeout=300, env=env, cwd=str(REPO_ROOT))
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "tortoise/turns/" in proc.stdout
    assert "sessions import --harness openclaw" in proc.stdout

    # #2120 review P2: asserting the message MENTIONS the command is a test of
    # copy, not of capability — it stayed green while `sessions import
    # --harness openclaw` exited 2 ("invalid choice"), because `sessions
    # import` kept its own hand-maintained harness list. Execute the printed
    # command so a second such list cannot silently re-appear: the probe is
    # expected to fail later (no such transcript, no server) but never on
    # harness admission.
    probe = subprocess.run(
        [sys.executable, "-m", "tortoise", "sessions", "import",
         "--harness", "openclaw", "--file", str(tmp_path / "absent.jsonl")],
        capture_output=True, text=True, timeout=300, env=env, cwd=str(REPO_ROOT))
    out = probe.stdout + probe.stderr
    assert "invalid choice" not in out, \
        f"sessions import refuses the harness the install guidance prints:\n{out}"
    # ...and assert the LEGITIMATE later failure too: a CLI that broke earlier
    # (an import error, a traceback) satisfies the check above on its own, which
    # is the same vacuous pass in a new place. The probe names an absent
    # transcript, so this is the only acceptable outcome.
    assert probe.returncode == 1 and "Session file not found" in out, \
        f"expected the absent-file failure, got rc={probe.returncode}:\n{out}"


def test_session_verify_reaches_openclaw_and_is_honestly_unverifiable():
    """`session verify --harness openclaw` must RESOLVE (the harness is in the
    derived registry) and must not claim to have fired an in-process plugin."""
    from tortoise import session_verify

    assert "openclaw" in session_verify.HARNESSES
    assert session_verify.HEADLESS_FIRABLE["openclaw"] is False
    reason = session_verify.UNVERIFIABLE_REASON["openclaw"]
    assert "not firable by this command" in reason
    assert "index.mjs" in reason


# ── the hosted leg's request contract (both languages) ────────────────────

#: The body the plugin posts is graded by the SERVER'S OWN model, not by a
#: hand-copy: `runHosted` is executed under a stubbed `fetch` and the JSON it
#: emitted is validated by the real `VolunteerContextRequest`. A seam that
#: drifts from the documented contract fails here instead of 422-ing in a
#: user's OpenClaw turn, where the fail-open catch makes it invisible.
_HOSTED_DRIVER = """
import { runHosted } from __ENTRY__;
let seen = null;
globalThis.fetch = async (url, options) => {
  seen = { url, method: options.method, body: options.body };
  return { ok: true, json: async () => ({ block: "hosted-block" }) };
};
const block = await runHosted("https://api.test.example", "k", "what do we know?", 500, {
  sessionId: "s-1",
  priorContext: "the-block-we-injected",
});
console.log(JSON.stringify({ seen, block }));
"""


@pytest.mark.skipif(
    _node_version() is None or _node_version() < _NODE_MIN,
    reason="node >= 22.18 required for the .mjs loader (esm + node:test)")
def test_hosted_body_is_the_contract_the_server_validates(tmp_path):
    """The plugin's hosted leg posted `{prompt}` — `POST /v1/context` requires
    `window`, so every hosted turn 422'd and the fail-open catch injected
    nothing, silently (the README's apiKey config is the ONLY reflex path for a
    user without the local CLI). Pin the emitted body against the real model."""
    from tortoise.hosted_api import VolunteerContextRequest

    node = shutil.which("node")
    driver = tmp_path / "hosted.mjs"
    driver.write_text(_HOSTED_DRIVER.replace("__ENTRY__", json.dumps(ENTRY.as_uri())))
    proc = subprocess.run(
        [node, str(driver)], capture_output=True, text=True, timeout=120,
        cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["block"] == "hosted-block"
    assert payload["seen"]["url"] == "https://api.test.example/v1/context"
    assert payload["seen"]["method"] == "POST"

    body = json.loads(payload["seen"]["body"])
    request = VolunteerContextRequest.model_validate(body)  # 422s if it drifts
    assert request.window[0].role == "user"
    assert request.window[0].content == "what do we know?"
    assert request.session_id == "s-1"
    assert request.prior_context == "the-block-we-injected"

    # …and the body this replaces is refused, so the pin is not vacuous.
    # Pydantic's own ValidationError is the precise shape of the 422 — a blind
    # ``Exception`` would also pass on an import error or a typo in the model.
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        VolunteerContextRequest.model_validate({"prompt": "what do we know?"})

# ── the REAL-SEAM grade (issue #2120 indicator 5 / the S3 verification row) ──
#
# The seam matrix's Verification section defines the grade as "executes the
# SHIPPED <seam> against a seeded embedded graph and asserts the per-harness
# output contract carries the reflex block".  Every other harness seam is
# graded with a FAKED reflex (a shell hook cannot be handed an in-process SDK);
# for OpenClaw that gap was the one #2120 acceptance indicator still unmet —
# the shipped handlers were graded against a stub, so "the reflex block reaches
# `prependContext`" was an inference about the stub rather than a measurement
# of the pipeline.  `test_framework_middleware.py` (#2125) sets the pattern for
# grading through the REAL reflex; this is the OpenClaw twin, and it grades
# BOTH directions of the seam in one run:
#
#   OUT   shipped `before_prompt_build` → REAL `tortoise volunteer` → the
#         seeded graph's own point text lands in `prependContext`;
#   OUT'  the re-mention turn is suppressed by the REAL reflex's stage-5
#         suppression, fed `prior_context` by the plugin's OWN continuity map
#         (not by the test), while a pointer the session has not seen yet still
#         gets through — and a fresh plugin instance re-fires the suppressed
#         one, so the silence is attributable to continuity and not to the
#         digest dedupe, a cold cache, or an error;
#   IN    shipped `llm_output` → the per-session spool the REAL
#         `parse_openclaw` files (`tortoise sessions import --harness
#         openclaw`).
#
# THE SECOND CLAIM IS ADDED MID-RUN ON PURPOSE.  With a static graph the
# re-mention turn's block is byte-identical to the first turn's, so `createDedupe`
# alone returns nothing and a continuity assertion passes vacuously — measured:
# with `priorContext: ""` hard-wired in the plugin the naive test still passed.
# Making the graph grow (via the reflex shim, on the second invocation) makes the
# second block DIFFERENT, so only `prior_context` can suppress the old pointer.
#
# Everything runs on the embedded lane (an explicit `db_path` beats an env URI),
# so the module needs no TORTOISE_DB_URI and no server.

_SEED_CLAIM = "The CI pipeline deploys via GitHub Actions on main merge."
_SEED_EXTRA = "The release calendar is frozen during the audit window."
_FIRST_PROMPT = "How is CI deploy triggered?"
#: An IMPLICIT re-mention — no wh-word, no trailing "?", not an aux-initial
#: question — because an explicit ask deliberately re-fires
#: (`volunteer._is_explicit_ask`), which would make suppression unreachable.
_RE_MENTION = ("So CI deploys via GitHub Actions on main merge, and the "
               "release calendar is frozen during the audit window.")

_SEED = """
import os, sys
from tortoise.sdk import TortoiseSDK
sdk = TortoiseSDK(db_path=os.environ["TORTOISE_DB_PATH"])
proj = sdk._get_proj()

def add(stmt):
    # `create_point` was RETIRED in #4282 (→ `create_entity`), and a retired
    # name RAISES at call time (#3836 (c)) — so this seed script died on its
    # first statement and every assertion below the `check=True` subprocess
    # never ran. It lives in the `_SEED` STRING, which is why no AST scan saw
    # it. The private door is the one the retired public door delegated to.
    ev = sdk._create_point("evidence", stmt + " [supporting record]")
    claim = sdk._create_point("statement", stmt)
    sdk._create_operator("IMPL", ev["id"], [claim["id"]])
    for pid in (claim["id"], ev["id"]):
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.confidence=0.9231, "
            "n.posterior_alpha=12.0, n.posterior_beta=1.0", params={"id": pid})

add(os.environ["TORTOISE_SEED_CLAIM"])
if len(sys.argv) > 1:
    # Seed Turn-2 extra item as a live :Event decision (guardrail-eligible under
    # OpenClaw's Turn-2+ `guardrail_only` prependContext protection, #15948).
    sdk._create_event(sys.argv[1], "decision", status="live")
sdk.close()
"""

#: `execFile(command, ["volunteer"])` means the reflex must be ONE executable,
#: so the grade addresses it through a shim — exactly what a user with a
#: non-PATH `tortoise` configures.  On its SECOND invocation it grows the graph
#: (see the note above); afterwards it is a plain passthrough.
_SHIM = """#!/bin/sh
n=0
[ -f "$TORTOISE_SHIM_STATE" ] && n=$(cat "$TORTOISE_SHIM_STATE")
n=$((n + 1))
echo "$n" > "$TORTOISE_SHIM_STATE"
if [ "$n" = "2" ]; then
  "$TORTOISE_SHIM_PY" "$TORTOISE_SEED_SCRIPT" "$TORTOISE_SEED_EXTRA" >/dev/null 2>&1
fi
exec "$TORTOISE_SHIM_PY" -m tortoise "$@"
"""

_REAL_SEAM_DRIVER = """
const entry = await import(process.env.TORTOISE_ENTRY_URL);
const plugin = entry.default;

function harness() {
  const handlers = {};
  // `timeoutMs`: the plugin's shipped default is 800 ms and a local reflex is
  // measured at ~10 s/turn on this box (#8959, its own issue).  An explicit
  // budget here grades the SEAM's contract instead of re-reporting that defect.
  const api = {
    config: { command: process.env.TORTOISE_COMMAND, capture: true, timeoutMs: 120000 },
    on(name, fn) { handlers[name] = fn; },
  };
  return { handlers, api };
}

function turn(handlers, prompt, sessionKey) {
  return handlers.before_prompt_build(
    { prompt, sessionId: sessionKey },
    { trigger: "user", sessionKey, agentId: "agent-1" },
  );
}

const first = harness();
plugin(first.api);
const injected = await turn(first.handlers, process.env.TORTOISE_FIRST_PROMPT, "sess-real");
const reMention = await turn(first.handlers, process.env.TORTOISE_RE_MENTION, "sess-real");

// direction IN: the shipped capture handler owns the spool write
await first.handlers.llm_output(
  {
    prompt: process.env.TORTOISE_RE_MENTION,
    assistantTexts: ["Noted."],
    sessionId: "sess-real",
  },
  { sessionKey: "sess-real", agentId: "agent-1" },
);

// A FRESH session starts with NO continuity: the re-mention must re-fire.
const second = harness();
plugin(second.api);
const fresh = await turn(second.handlers, process.env.TORTOISE_RE_MENTION, "sess-fresh");

console.log(JSON.stringify({
  first: injected?.prependContext ?? null,
  second: reMention?.prependContext ?? null,
  fresh: fresh?.prependContext ?? null,
}));
"""


@pytest.mark.skipif(
    _node_version() is None or _node_version() < _NODE_MIN,
    reason="node >= 22.18 required for the .mjs loader (esm + node:test)")
def test_real_seam_both_directions_over_a_seeded_graph(tmp_path):
    """#2120 indicator 5 (and the S3 verification row): the SHIPPED plugin,
    driven through the REAL `tortoise volunteer` reflex over a seeded embedded
    graph, injects that graph's own point text — its re-mention turn is
    suppressed by the reflex on the plugin's own continuity input — and its
    capture handler writes a spool the REAL `parse_openclaw` files."""
    node = shutil.which("node")
    db = tmp_path / "real-seam.db"
    spool_dir = tmp_path / "spool"
    home = tmp_path / "home"
    home.mkdir()

    seed_script = tmp_path / "seed.py"
    seed_script.write_text(_SEED)
    shim = tmp_path / "tortoise-shim"
    shim.write_text(_SHIM)
    shim.chmod(0o755)
    driver = tmp_path / "real-seam.mjs"
    driver.write_text(_REAL_SEAM_DRIVER)

    env = {
        **os.environ,
        "TORTOISE_DB_PATH": str(db),
        "TORTOISE_DB_URI": "",          # embedded lane, never a shared graph
        "HOME": str(home),              # no user-global creds => the local leg
        "PYTHONPATH": str(REPO_ROOT),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "TORTOISE_SEED_CLAIM": _SEED_CLAIM,
        "TORTOISE_SEED_EXTRA": _SEED_EXTRA,
        "TORTOISE_SEED_SCRIPT": str(seed_script),
        "TORTOISE_COMMAND": str(shim),
        "TORTOISE_SHIM_PY": sys.executable,
        "TORTOISE_SHIM_STATE": str(tmp_path / "shim-count"),
        "TORTOISE_ENTRY_URL": ENTRY.as_uri(),
        "TORTOISE_FIRST_PROMPT": _FIRST_PROMPT,
        "TORTOISE_RE_MENTION": _RE_MENTION,
        "TORTOISE_OPENCLAW_SPOOL_DIR": str(spool_dir),
        # This box exports a real key; `command` wins over it, but clearing it
        # keeps the run from depending on that precedence.
        "TORTOISE_API_KEY": "",
    }
    # Turn 1 needs the SINGLE-claim graph, so seeding is a separate step: the
    # shim adds the second claim on reflex invocation #2.
    subprocess.run(
        [sys.executable, str(seed_script)], env=env, check=True,
        capture_output=True, timeout=600, cwd=str(REPO_ROOT))

    proc = subprocess.run(
        [node, str(driver)], capture_output=True, text=True, timeout=900,
        env=env, cwd=str(tmp_path))
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout)

    # ── direction OUT: the REAL reflex's block reaches prependContext ─────
    assert out["first"], (
        "the shipped handler injected nothing through the REAL reflex — the "
        f"seam is silently dead:\n{proc.stderr}")
    assert _SEED_CLAIM in out["first"], (
        "the block did not carry the seeded graph's own text, so this grades "
        f"the stub, not the seam: {out['first']!r}")
    assert _SEED_EXTRA not in out["first"], (
        "the second claim must NOT be in the graph yet, or the re-mention turn "
        f"cannot distinguish continuity from the digest dedupe: {out['first']!r}")

    # ── continuity: the reflex suppresses what this session already saw ───
    assert out["second"] is not None, (
        "the re-mention turn injected NOTHING: that is the digest dedupe (a "
        "byte-identical block) or a dead reflex, not continuity — the second "
        f"claim should have got through: {out!r}")
    assert _SEED_CLAIM not in out["second"], (
        "the re-mention re-fired a pointer this session already injected: the "
        f"plugin did not hand the reflex its prior_context: {out['second']!r}")
    assert _SEED_EXTRA in out["second"], (
        "the not-yet-surfaced pointer did not get through, so the block was "
        f"empty/failed for an unrelated reason: {out['second']!r}")

    # ── …and the control: without continuity the SAME turn re-fires ───────
    assert out["fresh"] and _SEED_CLAIM in out["fresh"], (
        "a fresh plugin instance (no continuity) did not re-fire, so "
        "`second`'s silence is not attributable to continuity at all: "
        f"{out!r}")

    # ── direction IN: the shipped capture handler's spool is fileable ─────
    spools = sorted(spool_dir.glob("*.jsonl"))
    assert len(spools) == 1, (
        f"expected ONE file per session in {spool_dir}, got {spools}")
    assert parse_openclaw(spools[0]) == [
        {"role": "user", "content": _RE_MENTION},
        {"role": "assistant", "content": "Noted."},
    ], f"the plugin's spool and the parser drifted: {parse_openclaw(spools[0])!r}"


def _plugin_int_constant(name: str) -> int:
    """Read an integer constant out of the shipped ``index.mjs``.

    The plugin is JavaScript and the reflex is Python, so its window bound is
    MIRRORED rather than imported. A mirror that drifts is not a smaller bound —
    it is no bound at all: a narrower one silently truncates turns it could have
    sent, a wider one builds a window the validator REJECTS, and the rejection
    is swallowed by the fail-open boundary as an empty injection.

    Identifiers and ``*``/``+``/``-`` are resolved (the constants are written as
    ``15 * 1024`` and as ``REFLEX_MAX_WINDOW_BYTES -
    REFLEX_PER_TURN_OVERHEAD_BYTES``), because pinning only the OPERANDS leaves
    the DERIVED budget free to drift — measured in review: widening
    ``REFLEX_PROMPT_MAX_BYTES`` by 64 bytes left every test green. No ``eval``:
    the grammar accepted here is digits, identifiers and those three operators.
    """
    src = ENTRY.read_text(encoding="utf-8")
    consts = {
        m.group(1): m.group(2)
        for m in re.finditer(r"export const ([A-Z][A-Z0-9_]*)\s*=\s*([^;]+);", src)
    }

    def value_of(expr: str, *, _depth: int = 0) -> int:
        assert _depth < 8, f"constant expression too deep in {ENTRY}: {expr!r}"
        total, sign = 0, 1
        for raw in re.split(r"([+-])", expr):
            term = raw.strip()
            if not term:
                continue
            if term == "+":
                sign = 1
                continue
            if term == "-":
                sign = -1
                continue
            assert re.fullmatch(r"[A-Za-z_0-9*\s]+", term), (
                f"unsupported token {term!r} in {name}'s expression")
            product = 1
            for part in term.split("*"):
                part = part.strip()
                if part.isdigit():
                    product *= int(part)
                else:
                    assert part in consts, f"{part} is not a module constant"
                    product *= value_of(consts[part], _depth=_depth + 1)
            total += sign * product
            sign = 1
        return total

    assert name in consts, f"{name} is not a plain integer expression in {ENTRY}"
    return value_of(consts[name])


def test_plugin_window_budget_is_the_reflexs_own_constant():
    """The plugin's byte budget must equal the reflex's, not restate a guess.

    ``validate_request`` (tortoise/volunteer.py) charges the UTF-8 bytes of each
    turn's content plus ``PER_TURN_OVERHEAD_BYTES`` against ``MAX_WINDOW_BYTES``;
    the plugin sends ONE turn, so its content budget is
    ``MAX_WINDOW_BYTES - PER_TURN_OVERHEAD_BYTES``. Measured before #11583's fix:
    a 15,000-CHARACTER slice sent 45,000 bytes for CJK, the reflex refused it,
    and the fail-open catch made the turn look like "nothing to inject".
    """
    from tortoise.volunteer import MAX_WINDOW_BYTES, PER_TURN_OVERHEAD_BYTES

    assert _plugin_int_constant("REFLEX_MAX_WINDOW_BYTES") == MAX_WINDOW_BYTES
    assert (
        _plugin_int_constant("REFLEX_PER_TURN_OVERHEAD_BYTES")
        == PER_TURN_OVERHEAD_BYTES
    )
    # The budget `boundedPrompt` actually enforces is DERIVED, so it must be
    # pinned too: widening it by the per-turn overhead keeps every other
    # assertion green while one byte over the boundary becomes a silent no-op.
    budget = _plugin_int_constant("REFLEX_PROMPT_MAX_BYTES")
    assert budget == MAX_WINDOW_BYTES - PER_TURN_OVERHEAD_BYTES

    # …and the boundary is the VALIDATOR's, not our arithmetic: the exact
    # budget is accepted, one byte more is refused. Asserted through the real
    # `validate_request` so a change to the validator's accounting reddens here.
    from tortoise.volunteer import VolunteerValidationError, validate_request

    at_cap = [{"role": "user", "content": "x" * budget}]
    validate_request(at_cap)  # must not raise
    with pytest.raises(VolunteerValidationError):
        validate_request([{"role": "user", "content": "x" * (budget + 1)}])


def test_plugin_session_id_bound_matches_the_hosted_model():
    """`session_id` is capped at 256 chars by the server's own model.

    The plugin sends the raw OpenClaw `sessionKey`, which a gateway is free to
    mint at any length. An over-long key makes EVERY hosted turn a 422, and
    `!response.ok` turns that into an empty injection for the whole session —
    the same silent fail-open the hosted-body fix removed, reintroduced through
    a different field. The bound is mirrored, so pin it to the model.
    """
    from tortoise.hosted_api import VolunteerContextRequest

    field = VolunteerContextRequest.model_fields["session_id"]
    limits = [m.max_length for m in field.metadata if hasattr(m, "max_length")]
    assert limits == [256], f"the hosted model's session_id bound moved: {limits}"
    assert _plugin_int_constant("MAX_SESSION_ID_CHARS") == limits[0]
