"""#14904 — write the config the RUNNING pi loader reads, and prove it.

THE DEFECT. `tortoise onboard --harness pi` wrote the `mcp-client` extension's pair
(`.mcp.json` / `~/.pi/agent/.mcp.json`) on every box. pi's BUILT-IN MCP loader —
which ships ON and which nothing replaces, because the extension does not register
`/mcp` — reads a DIFFERENT pair (`.pi/mcp.json` / `~/.pi/agent/mcp.json`). On a pi
without the extension the installer wrote a file no loader reads, and the verdict
proved the ENDPOINT: "26 tools registered" about a session that had none.

MEASURED, scratch HOME, `pi mcp list` against the file this installer writes:

    before (entry in .mcp.json only)
      "No MCP servers configured. Add them to ~/.pi/agent/mcp.json or .pi/mcp.json."
    after (entry in ~/.pi/agent/mcp.json, exposure: direct)
      "stub: connected, 1 tool (direct, global) ... tools: ping"

REDS ON REVERT: every test here that asserts a plain-pi install lands in
`~/.pi/agent/mcp.json` reds against the old every-box-writes-`.mcp.json` behaviour,
and `test_a_plain_pi_box_calls_the_extension_file_a_DOWN_class` reds against the old
verdict, which read back its own write and greened it.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tortoise import harness_onboard, mcp_selfcheck


def _home_without_extension(tmp_path: Path, monkeypatch) -> Path:
    """A plain pi box: built-in loader only, no `mcp-client` extension.

    `sandbox_home` in `test_mcp_selfcheck` declares the extension because the tests
    there exercise ITS semantics; this is the OTHER box — the customer's — and it is
    the one #14904 is about.
    """
    home = tmp_path / "home-plain"
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _home_with_extension(tmp_path: Path, monkeypatch) -> Path:
    """A fleet box: both loaders enabled, which is the shape measured on cmux."""
    home = tmp_path / "home-ext"
    ext = home / ".pi" / "agent" / "extensions" / "mcp-client"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "index.ts").write_text("// installed\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()      # bound the upward walk, as the sibling suite does
    return project


# ── 1 · detection: which loader RUNS on this box ─────────────────────────

def test_a_plain_pi_box_has_only_the_builtin_loader(tmp_path, monkeypatch):
    _home_without_extension(tmp_path, monkeypatch)
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == ["pi-builtin"]


def test_a_fleet_pi_box_has_BOTH_loaders(tmp_path, monkeypatch):
    """The extension does NOT replace the built-in: it registers no `/mcp`."""
    _home_with_extension(tmp_path, monkeypatch)
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == [
        "mcp-client", "pi-builtin"]


def test_a_DISABLED_extension_is_not_installed(project, tmp_path, monkeypatch):
    """On disk but disabled is a different box, and pi's settings say which."""
    home = _home_with_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-mcp-client"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed() is False
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == ["pi-builtin"]


def test_an_extension_enabled_from_outside_pis_roots_counts_as_installed(
        tmp_path, monkeypatch):
    """The `extensions` setting is the authority on what loads, not the directory."""
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["/opt/pi-ext/mcp-client/index.ts"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed() is True
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == [
        "mcp-client", "pi-builtin"]


def test_the_builtin_loader_can_be_disabled_by_name(tmp_path, monkeypatch):
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck.active_loaders("pi") == ()


# ── 2 · the install writes where the running loader reads ────────────────

def test_a_plain_pi_install_writes_the_BUILTIN_user_layer(project, tmp_path,
                                                          monkeypatch):
    """THE FIX. Not `.mcp.json` — `~/.pi/agent/mcp.json`, read unconditionally."""
    home = _home_without_extension(tmp_path, monkeypatch)
    result = harness_onboard.write_config("pi", project, scope="auto")
    target = home / ".pi" / "agent" / "mcp.json"
    assert result.wrote == [str(target)], result.actions + result.refusals
    assert not (project / ".mcp.json").exists(), (
        "the extension's file must not be written on a box without the extension")
    entry = json.loads(target.read_text())["mcpServers"]["tortoise"]
    assert entry["exposure"] == "direct"
    assert entry["timeout"] == harness_onboard.EAGER_TIMEOUT_S
    assert "lazy" not in entry and "timeoutMs" not in entry, (
        "the extension's tier vocabulary has no meaning to the built-in loader")


def test_the_eager_key_is_the_LOADERS_not_the_harnesss():
    """Two loaders, two vocabularies — the entry must not speak the other one."""
    builtin = harness_onboard.bridge_entry(harness="pi", loader="pi-builtin")
    assert builtin["exposure"] == "direct"
    assert "lazy" not in builtin
    extension = harness_onboard.bridge_entry(harness="pi", loader="mcp-client")
    assert extension["lazy"] is False
    assert extension["timeoutMs"] == harness_onboard.EAGER_TIMEOUT_MS
    assert "exposure" not in extension


def test_a_fleet_pi_install_still_writes_the_extension_project_layer(
        project, tmp_path, monkeypatch):
    """No behaviour change where the extension IS the loader (#14897 stays fixed)."""
    _home_with_extension(tmp_path, monkeypatch)
    result = harness_onboard.write_config("pi", project, scope="auto")
    target = project / ".mcp.json"
    assert str(target) in result.wrote, result.actions + result.refusals
    entry = json.loads(target.read_text())["mcpServers"]["tortoise"]
    assert entry["lazy"] is False and entry["timeoutMs"] == harness_onboard.EAGER_TIMEOUT_MS


def test_an_explicit_project_scope_is_honoured_and_says_it_needs_trust(
        project, tmp_path, monkeypatch):
    """The caller asked for that layer; it is written, and its gate is NAMED."""
    home = _home_without_extension(tmp_path, monkeypatch)
    result = harness_onboard.write_config("pi", project, scope="project")
    target = project / ".pi" / "mcp.json"
    assert str(target) in result.wrote, result.actions + result.refusals
    note = " ".join(result.actions)
    assert "TRUST" in note and "--scope user" in note, result.actions
    assert not (home / ".pi" / "agent" / "mcp.json").exists()


def test_the_install_is_idempotent(project, tmp_path, monkeypatch):
    home = _home_without_extension(tmp_path, monkeypatch)
    first = harness_onboard.write_config("pi", project, scope="auto")
    assert first.wrote
    before = (home / ".pi" / "agent" / "mcp.json").read_text()
    second = harness_onboard.write_config("pi", project, scope="auto")
    assert second.wrote == [], "a byte-identical re-run must not rewrite"
    assert second.planned, "and it must SAY the file is already right"
    assert (home / ".pi" / "agent" / "mcp.json").read_text() == before


def test_no_enabled_loader_refuses_instead_of_writing(project, tmp_path, monkeypatch):
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    result = harness_onboard.write_config("pi", project, scope="auto")
    assert result.wrote == [] and result.planned == []
    assert any("no MCP loader is enabled" in r for r in result.refusals), result.refusals


# ── 3 · the verdict FAILS on the shape that used to green ────────────────

def test_a_plain_pi_box_calls_the_extension_file_a_DOWN_class(
        project, tmp_path, monkeypatch):
    """THE RED. Pre-fix this install was written to `.mcp.json` and read back OK."""
    _home_without_extension(tmp_path, monkeypatch)
    (project / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": harness_onboard.bridge_entry(harness="pi")}}),
        encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.LOADER_IGNORES_FILE, verdict.line()
    assert verdict.exit_code == 1, "a file nobody reads is DOWN, not an abstention"
    assert verdict.loader == "", "no ENABLED loader owns the file"
    assert "mcp-client" in verdict.detail and "mcp.json" in verdict.fix
    assert verdict.tier == mcp_selfcheck.TIER_NONE, (
        "a layer nothing reads has no tier to report")


def test_the_builtin_project_layer_is_an_ABSTENTION_not_a_green(
        project, tmp_path, monkeypatch):
    """Read only after PROJECT TRUST — so it cannot be greened as 'tools present'."""
    _home_without_extension(tmp_path, monkeypatch)
    (project / ".pi").mkdir()
    (project / ".pi" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": harness_onboard.bridge_entry(
            harness="pi", loader="pi-builtin")}}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PROJECT_NOT_TRUSTED, verdict.line()
    assert verdict.exit_code == 3
    assert "TRUST" in verdict.detail and "--scope user" in verdict.fix
    assert verdict.loader == "pi-builtin"


def test_a_plain_pi_install_after_the_fix_classifies_from_the_builtin_layer(
        project, tmp_path, monkeypatch):
    """GREEN after the fix: the file it wrote IS the file the loader reads."""
    _home_without_extension(tmp_path, monkeypatch)
    harness_onboard.write_config("pi", project, scope="auto")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.loader == "pi-builtin"
    assert str(Path(verdict.source).name) == "mcp.json"
    assert verdict.tier == mcp_selfcheck.TIER_NONE


def test_a_fleet_box_still_resolves_through_the_extension(project, tmp_path,
                                                          monkeypatch):
    """The fleet's own shape is unchanged: extension layer, `mcp-client`, tiered."""
    _home_with_extension(tmp_path, monkeypatch)
    harness_onboard.write_config("pi", project, scope="auto")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.loader == "mcp-client"
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED
    assert verdict.tier == mcp_selfcheck.TIER_EAGER


def test_no_loader_is_its_own_class(tmp_path, monkeypatch):
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=tmp_path)
    assert verdict.status == mcp_selfcheck.NO_LOADER, verdict.line()
    assert verdict.exit_code == 1
    assert "built-in" in verdict.fix and "mcp-client" in verdict.fix


# ── 4 · every harness states which loader owns its declared path ─────────

def test_every_harness_has_a_loader_model():
    """No harness is left with paths and no loader — that IS the defect class."""
    for harness in mcp_selfcheck.HARNESS_CONFIG_PATHS:
        assert mcp_selfcheck.HARNESS_LOADERS.get(harness), harness
        declared = set(mcp_selfcheck.HARNESS_CONFIG_PATHS[harness])
        owned = {
            path
            for loader in mcp_selfcheck.HARNESS_LOADERS[harness]
            for path in (*loader.project, *loader.user)
        }
        assert declared == owned, (
            f"{harness}: declared paths and loader layers disagree — "
            f"{declared ^ owned}")


def test_an_UNKNOWN_project_trust_gate_is_declared_unknown():
    """`None` is a finding, not a hole: only pi's built-in layer is MEASURED gated."""
    gated = {loader.name: loader.trust_gated_project
             for loaders in mcp_selfcheck.HARNESS_LOADERS.values()
             for loader in loaders}
    assert gated["pi-builtin"] is True
    assert gated["mcp-client"] is False
    assert gated["claude-code"] is None and gated["cursor"] is None, (
        "not established for these — say so rather than assume either answer")


def test_the_loader_note_no_longer_claims_the_green_is_only_an_endpoint():
    """The prose has to match the mechanism: the loader is now NAMED in the verdict."""
    note = mcp_selfcheck.HARNESS_LOADER_NOTES["pi"]
    assert "built-in" in note.lower() and ".mcp.json" in note
    assert "proves the ENDPOINT" not in note
