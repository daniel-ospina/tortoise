"""#17969 — verified setup support for seven added coding harnesses.

Covers the contract the issue names: verified config paths (project/user and
env overrides), native entry shapes, JSONC comment/trailing-comma preservation,
merge + instructions idempotency and `--uninstall`, diff printing, and
`mcp_selfcheck` classification (including automatic OAuth and disabled entries)
for GitHub Copilot, Gemini CLI, Windsurf, OpenCode, Aider, Kiro, Cline and
Kilo Code. Paths are pinned from the primary vendor docs read 2026-12-31 —
never guessed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tortoise import harness_onboard, mcp_selfcheck

MCP_URL = "https://api.premiselabs.co/mcp"

PROJECT_HARNESSES = {
    "gemini": ".gemini/settings.json",
    # `--scope project` on a fresh repo creates the SHARED project file; the
    # local override is only written when it already exists (it shadows shared).
    "windsurf": ".devin/mcp_config.json",
    "opencode": "opencode.jsonc",
    "kiro": ".kiro/settings/mcp.json",
    "kilocode": "kilo.jsonc",
}
USER_HARNESSES = {
    "copilot": ".copilot/mcp-config.json",
    "cline": ".cline/data/settings/cline_mcp_settings.json",
}
ALL_MCP_HARNESSES = tuple(PROJECT_HARNESSES) + tuple(USER_HARNESSES)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in (
        "TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY", "COPILOT_HOME",
        "CLINE_MCP_SETTINGS_PATH", "CLINE_DIR", "CLINE_DATA_DIR",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


def _project(tmp_path: Path, name: str = "project") -> Path:
    project = tmp_path / name
    project.mkdir()
    (project / ".git").mkdir()
    return project


def _expected_path(harness: str, home: Path, project: Path) -> Path:
    if harness in PROJECT_HARNESSES:
        return project / PROJECT_HARNESSES[harness]
    return home / USER_HARNESSES[harness]


def _entry(doc: dict, harness: str) -> dict:
    if harness == "opencode":
        return doc["mcp"]["servers"]["tortoise"]
    if harness == "kilocode":
        return doc["mcp"]["tortoise"]
    return doc["mcpServers"]["tortoise"]


# ── 1 · config path + native bridge entry + idempotency ────────────────────

@pytest.mark.parametrize("harness", ALL_MCP_HARNESSES)
def test_write_config_uses_verified_path_and_native_shape(
        harness, tmp_path, isolated_home):
    project = _project(tmp_path)
    result = harness_onboard.write_config(harness, project, url=MCP_URL)
    assert not result.refusals, result.refusals
    expected = _expected_path(harness, isolated_home, project)
    assert result.wrote == [str(expected)]
    assert expected.is_file()

    doc = json.loads(mcp_selfcheck.strip_jsonc(expected.read_text(encoding="utf-8")))
    entry = _entry(doc, harness)
    assert entry["command"] == "tortoise-mcp-bridge" or entry["command"][0] == (
        "tortoise-mcp-bridge")
    if harness == "copilot":
        assert entry == {
            "type": "stdio", "command": "tortoise-mcp-bridge", "args": [],
            "env": {"TORTOISE_MCP_URL": MCP_URL}, "tools": ["*"]}
    elif harness in ("opencode", "kilocode"):
        assert entry["command"] == ["tortoise-mcp-bridge"]
        assert entry["environment"] == {"TORTOISE_MCP_URL": MCP_URL}
        assert entry["type"] == "local"
        assert ("enabled" in entry) is (harness == "kilocode")
        if harness == "kilocode":
            assert entry["enabled"] is True
    else:
        assert entry == {
            "command": "tortoise-mcp-bridge", "args": [],
            "env": {"TORTOISE_MCP_URL": MCP_URL}}

    verdict = mcp_selfcheck.classify(harness, project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.transport == "stdio"
    assert verdict.source == str(expected)

    second = harness_onboard.write_config(harness, project, url=MCP_URL)
    assert second.wrote == [] and not second.diffs and not second.refusals, (
        "a second identical install must be byte-identical (idempotent)")


@pytest.mark.parametrize("harness", ALL_MCP_HARNESSES)
def test_write_config_preserves_foreign_servers_and_prints_a_diff(
        harness, tmp_path, isolated_home):
    project = _project(tmp_path)
    expected = _expected_path(harness, isolated_home, project)
    expected.parent.mkdir(parents=True, exist_ok=True)
    if harness == "opencode":
        original = {"mcp": {"servers": {"other": {"type": "remote",
                                                  "url": "https://other.invalid/mcp"}}}}
    elif harness == "kilocode":
        original = {"mcp": {"other": {"type": "remote",
                                       "url": "https://other.invalid/mcp"}}}
    else:
        original = {"mcpServers": {"other": {"command": "other-server"}}}
    expected.write_text(json.dumps(original, indent=2), encoding="utf-8")

    dry = harness_onboard.write_config(harness, project, url=MCP_URL,
                                       dry_run=True)
    assert dry.planned == [str(expected)] and dry.wrote == []
    assert dry.diffs and "tortoise" in dry.diffs[0], (
        "the installer must print the merge diff for consent (#14263)")
    assert json.loads(expected.read_text(encoding="utf-8")) == original, (
        "dry-run must not write")

    real = harness_onboard.write_config(harness, project, url=MCP_URL)
    assert real.wrote == [str(expected)] and real.diffs
    after = json.loads(expected.read_text(encoding="utf-8"))
    if harness == "opencode":
        assert after["mcp"]["servers"]["other"]["url"] == "https://other.invalid/mcp"
    elif harness == "kilocode":
        assert after["mcp"]["other"]["url"] == "https://other.invalid/mcp"
    else:
        assert after["mcpServers"]["other"] == {"command": "other-server"}


def test_copilot_home_and_cline_settings_env_overrides(tmp_path, monkeypatch,
                                                       isolated_home):
    project = _project(tmp_path)
    custom_copilot = tmp_path / "copilot-home"
    monkeypatch.setenv("COPILOT_HOME", str(custom_copilot))
    copilot = harness_onboard.write_config("copilot", project, url=MCP_URL)
    assert copilot.wrote == [str(custom_copilot / "mcp-config.json")]

    custom_cline = tmp_path / "custom" / "cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(custom_cline))
    cline = harness_onboard.write_config("cline", project, url=MCP_URL)
    assert cline.wrote == [str(custom_cline)]


def test_xdg_config_home_moves_new_harness_user_configs(tmp_path, monkeypatch,
                                                         isolated_home):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    project = _project(tmp_path)
    for harness, rel in (
        ("windsurf", "devin/mcp_config.json"),
        ("opencode", "opencode/opencode.jsonc"),
        ("kilocode", "kilo/kilo.jsonc"),
    ):
        result = harness_onboard.write_config(harness, project, url=MCP_URL,
                                              scope="user")
        assert not result.refusals, (harness, result.refusals)
        assert result.wrote == [str(xdg / rel)], (harness, result.wrote)


def test_nested_container_is_created_when_missing(tmp_path, isolated_home):
    project = _project(tmp_path)
    for harness, filename, original in (
        ("opencode", "opencode.jsonc", '{\n  // keep\n  "model": "m"\n}\n'),
        ("kilocode", "kilo.jsonc", '{\n  "model": "m"\n}\n'),
    ):
        path = project / filename
        path.write_text(original, encoding="utf-8")
        result = harness_onboard.write_config(harness, project, url=MCP_URL)
        assert not result.refusals, (harness, result.refusals)
        parsed = json.loads(mcp_selfcheck.strip_jsonc(
            path.read_text(encoding="utf-8")))
        assert _entry(parsed, harness)["type"] == "local"
        assert mcp_selfcheck.classify(
            harness, project_dir=project).status == (
                mcp_selfcheck.RESOLVES_UNPROBED)


def test_jsonc_comments_and_trailing_commas_survive_a_merge(tmp_path, isolated_home):
    project = _project(tmp_path)
    for harness, filename, document in (
        ("opencode", "opencode.jsonc", """{
  // keep this comment
  "model": "x/y",
  "mcp": {
    "servers": {
      "other": {"type": "remote", "url": "https://other.invalid/mcp",}, // trailing
    },
  },
}
"""),
        ("kilocode", "kilo.jsonc", """{
  // keep this comment
  "model": "m",
  "mcp": {
    "other": {"type": "remote", "url": "https://other.invalid/mcp",},
  },
}
"""),
    ):
        path = project / filename
        path.write_text(document, encoding="utf-8")
        result = harness_onboard.write_config(harness, project, url=MCP_URL)
        assert not result.refusals, (harness, result.refusals)
        text = path.read_text(encoding="utf-8")
        assert "// keep this comment" in text
        if harness == "opencode":
            assert "// trailing" in text
        parsed = json.loads(mcp_selfcheck.strip_jsonc(text))
        assert _entry(parsed, harness)["command"] == ["tortoise-mcp-bridge"]
        assert mcp_selfcheck.classify(
            harness, project_dir=project).status == mcp_selfcheck.RESOLVES_UNPROBED
        second = harness_onboard.write_config(harness, project, url=MCP_URL)
        assert second.wrote == [] and not second.diffs


# ── 2 · mcp_selfcheck remote OAuth / env / disabled classification ─────────

REMOTE_DOCS = {
    "copilot": (".copilot/mcp-config.json",
                {"mcpServers": {"tortoise": {
                    "type": "http", "url": MCP_URL, "tools": ["*"]}}}),
    "gemini": (".gemini/settings.json",
               {"mcpServers": {"tortoise": {"httpUrl": MCP_URL}}}),
    "windsurf": (".devin/mcp_config.json",
                 {"mcpServers": {"tortoise": {"serverUrl": MCP_URL}}}),
    "opencode": ("opencode.jsonc",
                 {"mcp": {"servers": {"tortoise": {
                     "type": "remote", "url": MCP_URL}}}}),
    "kiro": (".kiro/settings/mcp.json",
             {"mcpServers": {"tortoise": {"url": MCP_URL}}}),
    "cline": (".cline/data/settings/cline_mcp_settings.json",
              {"mcpServers": {"tortoise": {
                  "type": "streamableHttp", "url": MCP_URL}}}),
    "kilocode": ("kilo.jsonc",
                 {"mcp": {"tortoise": {"type": "remote", "url": MCP_URL}}}),
}


@pytest.mark.parametrize("harness", tuple(REMOTE_DOCS))
def test_headerless_remote_entry_is_oauth_not_no_credential(
        harness, tmp_path, isolated_home, monkeypatch):
    rel, document = REMOTE_DOCS[harness]
    project = _project(tmp_path)
    target = (isolated_home / rel if harness in ("copilot", "cline")
              else project / rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document), encoding="utf-8")

    verdict = mcp_selfcheck.classify(harness, project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.transport == "http"
    # With --live the harness's own OAuth flow cannot be replayed by the probe:
    # abstain, never report `no-credential`, and never borrow an ambient key the
    # entry itself does not declare (a stale key must not turn an OAuth config
    # into a false DOWN).
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_not_in_entry")
    live = mcp_selfcheck.check(harness, project_dir=project, live=True)
    assert live.status == mcp_selfcheck.RESOLVES_UNPROBED, live.line()
    assert "OAuth" in live.detail


def test_opencode_project_oauth_replaces_user_static_auth(
        tmp_path, isolated_home):
    project = _project(tmp_path)
    project_config = project / "opencode.jsonc"
    user_config = isolated_home / ".config/opencode/opencode.jsonc"
    user_config.parent.mkdir(parents=True)
    remote = {"type": "remote", "url": MCP_URL}

    def write_config(path, entry):
        path.write_text(json.dumps({"mcp": {"servers": {"tortoise": entry}}}),
                        encoding="utf-8")

    write_config(user_config, {**remote, "oauth": False, "headers": {
        "Authorization": "Bearer {env:TORTOISE_API_KEY}"}})
    write_config(project_config, remote)
    verdict = mcp_selfcheck.check("opencode", project_dir=project, live=True)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert "OAuth" in verdict.detail
    assert verdict.source == str(project_config)

    write_config(project_config, {"disabled": True})
    verdict = mcp_selfcheck.classify("opencode", project_dir=project)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()
    assert verdict.source == str(project_config)


def test_loopback_oauth_auto_entry_is_still_probed(tmp_path, isolated_home,
                                                    monkeypatch):
    project = _project(tmp_path)
    entry = {"mcp": {"servers": {"tortoise": {
        "type": "remote", "url": "http://127.0.0.1:9/mcp"}}}}
    (project / "opencode.jsonc").write_text(json.dumps(entry), encoding="utf-8")
    called = []

    def fake_probe(**kwargs):
        called.append(kwargs)
        return mcp_selfcheck.Verdict(
            status=mcp_selfcheck.UNREACHABLE, detail="probe ran")

    monkeypatch.setattr(mcp_selfcheck, "probe", fake_probe)
    verdict = mcp_selfcheck.check("opencode", project_dir=project, live=True)
    assert called, "a loopback OAuth-auto entry must still be probed"
    assert verdict.status == mcp_selfcheck.UNREACHABLE

    entry["mcp"]["servers"]["tortoise"]["oauth"] = False
    (project / "opencode.jsonc").write_text(json.dumps(entry), encoding="utf-8")
    called.clear()
    verdict = mcp_selfcheck.check("opencode", project_dir=project, live=True)
    assert called, "a loopback oauth:false entry must still be probed"
    assert called[0]["send_credential"] is False, (
        "an oauth:false headerless entry declares no credential, so the probe "
        "must not borrow an ambient key")
    assert verdict.status == mcp_selfcheck.UNREACHABLE


def test_oauth_enabled_false_dict_is_not_a_credential_carrier(
        tmp_path, isolated_home, monkeypatch):
    project = _project(tmp_path)
    entry = {"mcp": {"servers": {"tortoise": {
        "type": "remote", "url": MCP_URL,
        "oauth": {"enabled": False}}}}}
    (project / "opencode.jsonc").write_text(json.dumps(entry), encoding="utf-8")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_not_in_entry")
    called = []
    monkeypatch.setattr(mcp_selfcheck, "probe",
                        lambda **kw: called.append(kw) or mcp_selfcheck.Verdict(
                            status=mcp_selfcheck.OK, detail="probe ran"))
    classified = mcp_selfcheck.classify("opencode", project_dir=project)
    assert classified.status == mcp_selfcheck.NO_CREDENTIAL, classified.line()
    live = mcp_selfcheck.check("opencode", project_dir=project, live=True)
    assert live.status == mcp_selfcheck.NO_CREDENTIAL, live.line()
    assert called == [], "a credential-less oauth-disabled entry must not be probed"
    # A real Authorization header still carries a credential even with OAuth off.
    entry["mcp"]["servers"]["tortoise"]["headers"] = {
        "Authorization": "Bearer tt_header_key"}
    (project / "opencode.jsonc").write_text(json.dumps(entry), encoding="utf-8")
    assert mcp_selfcheck.classify(
        "opencode", project_dir=project).status == mcp_selfcheck.RESOLVES_UNPROBED


@pytest.mark.parametrize("harness, rel, expression", [
    ("copilot", ".copilot/mcp-config.json", "${TORTOISE_API_KEY}"),
    ("gemini", ".gemini/settings.json", "${TORTOISE_API_KEY}"),
    ("windsurf", ".devin/mcp_config.json", "${env:TORTOISE_API_KEY}"),
    ("opencode", "opencode.jsonc", "{env:TORTOISE_API_KEY}"),
    ("kiro", ".kiro/settings/mcp.json", "${TORTOISE_API_KEY}"),
    ("kilocode", "kilo.jsonc", "{env:TORTOISE_API_KEY}"),
])
def test_header_env_var_is_recognised_and_unset_is_env_unset(
        harness, rel, expression, tmp_path, isolated_home):
    project = _project(tmp_path)
    target = (isolated_home / rel if harness == "copilot"
              else project / rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = json.loads(json.dumps(REMOTE_DOCS[harness][1]))
    entry = _entry(doc, harness)
    if harness == "opencode":
        entry["oauth"] = False
    if harness == "kilocode":
        entry["oauth"] = False
    entry["headers"] = {"Authorization": f"Bearer {expression}"}
    target.write_text(json.dumps(doc), encoding="utf-8")
    verdict = mcp_selfcheck.classify(harness, project_dir=project)
    assert verdict.status == mcp_selfcheck.ENV_UNSET, verdict.line()
    assert "$TORTOISE_API_KEY" in verdict.line()


@pytest.mark.parametrize("harness, rel, entry_update", [
    ("opencode", "opencode.jsonc", {"disabled": True}),
    ("kilocode", "kilo.jsonc", {"enabled": False}),
    ("kiro", ".kiro/settings/mcp.json", {"disabled": True}),
    ("cline", ".cline/data/settings/cline_mcp_settings.json",
     {"disabled": True}),
])
def test_native_disable_field_classifies_entry_disabled(
        harness, rel, entry_update, tmp_path, isolated_home):
    project = _project(tmp_path)
    target = (isolated_home / rel if harness == "cline" else project / rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = json.loads(json.dumps(REMOTE_DOCS[harness][1]))
    _entry(doc, harness).update(entry_update)
    target.write_text(json.dumps(doc), encoding="utf-8")
    verdict = mcp_selfcheck.classify(harness, project_dir=project)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()


def test_kilocode_writes_into_an_existing_mcp_servers_container(
        tmp_path, isolated_home):
    project = _project(tmp_path)
    path = project / "kilo.jsonc"
    path.write_text(json.dumps({"mcp": {"servers": {"tortoise": {
        "type": "remote", "url": "https://old.invalid/mcp"}}}}, indent=2),
        encoding="utf-8")
    result = harness_onboard.write_config("kilocode", project, url=MCP_URL)
    assert not result.refusals, result.refusals
    doc = json.loads(mcp_selfcheck.strip_jsonc(path.read_text(encoding="utf-8")))
    assert "tortoise" not in doc["mcp"], (
        "must not create a duplicate top-level mcp.tortoise entry when "
        "mcp.servers already owns the tortoise entry")
    entry = doc["mcp"]["servers"]["tortoise"]
    assert entry["command"] == ["tortoise-mcp-bridge"]
    assert "enabled" not in entry, (
        "OpenCode-shaped mcp.servers entries use `disabled`, not `enabled`")
    assert mcp_selfcheck.classify(
        "kilocode", project_dir=project).status == mcp_selfcheck.RESOLVES_UNPROBED
    second = harness_onboard.write_config("kilocode", project, url=MCP_URL)
    assert second.wrote == [] and not second.diffs


def test_kilocode_nested_mcp_servers_uses_opencode_disable_semantics(
        tmp_path, isolated_home):
    project = _project(tmp_path)
    path = project / "kilo.jsonc"
    path.write_text(json.dumps({"mcp": {"servers": {"tortoise": {
        "type": "remote", "url": MCP_URL, "disabled": True}}}}, indent=2),
        encoding="utf-8")
    verdict = mcp_selfcheck.check("kilocode", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()
    assert "disabled" in verdict.detail
    # The nested OpenCode shape ignores `enabled: false` (OpenCode uses disabled).
    path.write_text(json.dumps({"mcp": {"servers": {"tortoise": {
        "type": "remote", "url": MCP_URL, "enabled": False}}}}, indent=2),
        encoding="utf-8")
    assert mcp_selfcheck.classify(
        "kilocode", project_dir=project).status != mcp_selfcheck.ENTRY_DISABLED


def test_aliases_resolve_to_canonical_harnesses(tmp_path, isolated_home):
    project = _project(tmp_path)
    assert harness_onboard.write_config("kilo", project, url=MCP_URL).wrote == [
        str(project / "kilo.jsonc")]
    assert mcp_selfcheck.classify("kilo", project_dir=project).status == (
        mcp_selfcheck.RESOLVES_UNPROBED)
    alias_doc = project / ".gemini" / "settings.json"
    alias_doc.parent.mkdir(parents=True, exist_ok=True)
    alias_doc.write_text(json.dumps(
        {"mcpServers": {"tortoise": {"httpUrl": MCP_URL}}}), encoding="utf-8")
    assert mcp_selfcheck.classify(
        "gemini-cli", project_dir=project).status == mcp_selfcheck.RESOLVES_UNPROBED


# ── 3 · instructions, idempotency, uninstall; Aider has no MCP ─────────────

@pytest.mark.parametrize("harness, filename", [
    ("gemini", "GEMINI.md"),
    ("copilot", "AGENTS.md"),
    ("windsurf", "AGENTS.md"),
    ("opencode", "AGENTS.md"),
    ("kiro", "AGENTS.md"),
    ("cline", "AGENTS.md"),
    ("kilocode", "AGENTS.md"),
])
def test_instructions_are_marked_idempotent_and_reversible(
        harness, filename, tmp_path, isolated_home):
    project = _project(tmp_path)
    path = project / filename
    path.write_text("# User notes\n\nKeep this.\n", encoding="utf-8")
    first = harness_onboard.write_instructions(harness, project)
    assert not first.refusals and first.wrote == [str(path)]
    assert first.diffs and harness_onboard.BEGIN_MARK in path.read_text(
        encoding="utf-8")
    after_first = path.read_text(encoding="utf-8")
    second = harness_onboard.write_instructions(harness, project)
    assert second.wrote == [] and not second.diffs
    assert path.read_text(encoding="utf-8") == after_first
    removed = harness_onboard.remove_instructions(harness, project)
    assert not removed.refusals and removed.diffs
    assert path.read_text(encoding="utf-8") == "# User notes\n\nKeep this.\n"


def test_onboard_mcp_only_harness_does_not_fail_on_missing_capture_seam(
        tmp_path, isolated_home, monkeypatch):
    project = _project(tmp_path)
    ok = mcp_selfcheck.Verdict(
        status=mcp_selfcheck.OK, detail="live call succeeded — 26 tools registered")
    monkeypatch.setattr(mcp_selfcheck, "check", lambda *a, **k: ok)
    result = harness_onboard.onboard("copilot", project_dir=project, live=False)
    assert not result.refusals, result.refusals
    assert any("no capture/recall seam" in action for action in result.actions)
    assert result.verdict is ok
    assert (project / "AGENTS.md").is_file()


def test_windsurf_local_override_entry_is_read_and_wins(tmp_path, isolated_home):
    project = _project(tmp_path)
    shared = project / ".devin" / "mcp_config.json"
    local = project / ".devin" / "mcp_config.local.json"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text(json.dumps({"mcpServers": {"tortoise": {
        "serverUrl": "https://shared.invalid/mcp"}}}), encoding="utf-8")
    local.write_text(json.dumps({"mcpServers": {"tortoise": {
        "serverUrl": MCP_URL}}}), encoding="utf-8")

    verdict = mcp_selfcheck.classify("windsurf", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.source == str(local), (
        "the local override is the layer the harness loads; grading the shadowed "
        "shared file reports a verdict about a config windsurf ignores")
    assert str(local) in verdict.configs_read

    # A `devin mcp add`-style entry living ONLY in the local override is found.
    shared.unlink()
    verdict = mcp_selfcheck.classify("windsurf", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.source == str(local)

    # A field the override sets wins over the shared layer: the merged entry is
    # graded from the local layer, not the shadowed shared one.
    local.write_text(json.dumps({"mcpServers": {"tortoise": {
        "serverUrl": MCP_URL,
        "headers": {"Authorization": "Bearer ${env:TORTOISE_API_KEY}"}}}}),
        encoding="utf-8")
    shared.write_text(json.dumps({"mcpServers": {"tortoise": {
        "serverUrl": MCP_URL}}}), encoding="utf-8")
    merged = mcp_selfcheck.classify("windsurf", project_dir=project)
    assert merged.status == mcp_selfcheck.ENV_UNSET, merged.line()


@pytest.mark.parametrize("existing", [None, "shared", "local"])
def test_windsurf_project_write_targets_the_shared_file_unless_override_exists(
        existing, tmp_path, isolated_home):
    project = _project(tmp_path)
    shared = project / ".devin" / "mcp_config.json"
    local = project / ".devin" / "mcp_config.local.json"
    if existing == "shared":
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text("{}\n", encoding="utf-8")
    elif existing == "local":
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("{}\n", encoding="utf-8")

    result = harness_onboard.write_config("windsurf", project, url=MCP_URL,
                                          scope="project")
    assert not result.refusals, result.refusals
    expected = local if existing == "local" else shared
    # A fresh repo must get the SHARED, diff-reviewable file: the local override
    # is auto-excluded from Git, so creating it there loses the entry for the team.
    assert result.wrote == [str(expected)], (existing, result.wrote, expected)
    assert mcp_selfcheck.classify(
        "windsurf", project_dir=project).status == mcp_selfcheck.RESOLVES_UNPROBED


def test_aider_is_instructions_only_with_no_mcp_config(tmp_path, isolated_home):
    project = _project(tmp_path)
    refused = harness_onboard.write_config("aider", project, url=MCP_URL)
    assert refused.wrote == [] and refused.refusals
    assert "no MCP client support" in refused.refusals[0]
    assert list(project.iterdir()) == [project / ".git"] or all(
        p.name == ".git" for p in project.iterdir())

    # `--no-instructions` is an explicit opt-out and must leave CONVENTIONS.md alone.
    opted_out = harness_onboard.onboard("aider", project_dir=project, hooks=False,
                                        live=False, instructions=False)
    assert opted_out.wrote == [] and not opted_out.diffs, (
        "--no-instructions must not write the instruction file")
    assert not (project / "CONVENTIONS.md").exists()

    result = harness_onboard.onboard("aider", project_dir=project, hooks=False,
                                     live=False)
    assert not result.refusals, result.refusals
    assert result.verdict is None, "Aider has no MCP verdict to report on install"
    conventions = project / "CONVENTIONS.md"
    assert result.wrote == [str(conventions)]
    assert harness_onboard.BEGIN_MARK in conventions.read_text(encoding="utf-8")
    assert any("no MCP client support" in a for a in result.actions)

    second = harness_onboard.onboard("aider", project_dir=project, hooks=False)
    assert second.wrote == [] and not second.diffs and not second.refusals

    verdict = mcp_selfcheck.check("aider", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.NO_LOADER
    assert "no mcp client" in verdict.detail.lower()

    uninstall = harness_onboard.onboard("aider", project_dir=project,
                                        uninstall=True)
    assert not uninstall.refusals
    assert harness_onboard.BEGIN_MARK not in conventions.read_text(encoding="utf-8")


def test_harness_alias_parity():
    assert harness_onboard.HARNESS_ALIASES == mcp_selfcheck.HARNESS_ALIASES
    for alias, canonical in mcp_selfcheck.HARNESS_ALIASES.items():
        assert harness_onboard.canonical_harness(alias) == canonical
        assert mcp_selfcheck.canonical_harness(alias) == canonical


def test_alias_inactive_layers(tmp_path, monkeypatch):
    paths = mcp_selfcheck.HARNESS_CONFIG_PATHS
    monkeypatch.setitem(paths, "copilot", (*paths["copilot"], "unused.json"))
    assert mcp_selfcheck.inactive_layers("github-copilot", tmp_path) == ("unused.json",)


def test_alias_tier_origin(isolated_home):
    user = isolated_home / ".copilot/mcp-config.json"
    assert mcp_selfcheck.tier_origin("copilot-cli", str(user)) == f"inherited from {user}"


def test_copilot_static_check_prefers_project_over_user(tmp_path, isolated_home):
    project = _project(tmp_path)
    user = isolated_home / ".copilot/mcp-config.json"
    assert harness_onboard.write_config("copilot", project, url=MCP_URL).wrote == [str(user)]
    workspace = project / ".mcp.json"
    workspace.write_bytes(user.read_bytes())
    verdict = mcp_selfcheck.classify("copilot", project_dir=project)
    assert verdict.source == str(workspace)
