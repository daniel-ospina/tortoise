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

    ⛔ `PI_CODING_AGENT_DIR` IS CLEARED, not ignored: this module's whole subject is
    that the variable MOVES every pi path, so an inherited value addresses a
    directory the fixture never wrote. Measured before this line, on a box exporting
    it: `45 failed, 21 passed` — a `core` suite that is registered as hermetic red on
    correct code. The tests that EXERCISE the variable call `setenv` themselves,
    which restores it on teardown.
    """
    home = tmp_path / "home-plain"
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _home_with_extension(tmp_path: Path, monkeypatch) -> Path:
    """A fleet box: both loaders enabled, which is the shape measured on cmux.

    ⛔ THE FLEET'S OWN `extensions/.gitignore` IS PART OF THE SHAPE (round 14, P1).
    agent-infra#2841 leaves this file in `~/.pi/agent/extensions/` so pi stops loading
    the farmed `*.test.ts` suites as extensions, and it was MISSING from this fixture
    while the docstring claimed the shape was "measured on cmux" — so
    `test_a_fleet_pi_box_has_BOTH_loaders` could not fail, and the guard that answered
    `('pi-builtin',)` on the real box was invisible to the suite that pins it.
    """
    home = tmp_path / "home-ext"
    ext = home / ".pi" / "agent" / "extensions" / "mcp-client"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "index.ts").write_text("// installed\n", encoding="utf-8")
    (home / ".pi" / "agent" / "extensions" / ".gitignore").write_text(
        "# agent-infra#2841 — stop test suites being loaded as extensions.\n"
        "*.test.ts\n*.test.js\n*.spec.ts\n*.spec.js\n", encoding="utf-8")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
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
    """The `extensions` setting is the authority on what loads — when the path EXISTS.

    ⛔ A settings entry naming a path that is not there is not a loader: pi's
    `collectFilesFromPaths` skips it. Crediting the entry alone resolved through
    `mcp-client` with nothing to load and greened `.mcp.json`.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    outside = tmp_path / "opt" / "pi-ext" / "mcp-client"
    outside.mkdir(parents=True)
    (outside / "index.ts").write_text("// elsewhere\n", encoding="utf-8")
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": [str(outside / "index.ts")]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed() is True
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == [
        "mcp-client", "pi-builtin"]

    # …and a MISSING path is not one.
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": [str(tmp_path / "gone" / "mcp-client" / "index.ts")]}),
        encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed() is False


def test_the_builtin_loader_can_be_disabled_by_name(tmp_path, monkeypatch):
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck.active_loaders("pi") == ()


def test_a_fleet_BENIGN_ignore_rule_does_not_uncredit_the_extension(
        tmp_path, monkeypatch):
    """THE ROUND-14 P1. An ignore rule that cannot name `mcp-client` decides nothing.

    MEASURED on the fleet box before this test: `active_loaders('pi')` answered
    `('pi-builtin',)` while the session was running mcp-client's own `mcp_load` tools,
    because agent-infra#2841's `.gitignore` (`*.test.ts` / `*.spec.ts`) was read as
    "any rule at all ⇒ undecidable". The installer then targets the built-in's user
    layer while the live extension keeps reading `.mcp.json` — two live declarations,
    the shape `_other_active_declaration` exists to prevent and cannot see, because it
    only walks CREDITED loaders.
    """
    _home_with_extension(tmp_path, monkeypatch)          # writes that very `.gitignore`
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == [
        "mcp-client", "pi-builtin"]
    # …and the narrowed rule is the REASON: the old blanket predicate still says
    # "undecidable" for this root, so a revert to it must red here.
    root = Path.home() / ".pi" / "agent" / "extensions"
    assert not mcp_selfcheck._pi_root_ignore_may_hide_client(root)


@pytest.mark.parametrize("rule", ["**/*client*", "**/mcp-client", "mcp-client",
                                  "*", "mcp-client/**", "{mcp-client,other}",
                                  # ⛔ pi's matcher is CASE-INSENSITIVE (`ignore()` built
                                  # bare, `ignorecase = true`), so a differently-cased
                                  # rule hides the extension there. Case-sensitive
                                  # `fnmatch` answered "cannot hide" and CREDITED it.
                                  "*CLIENT*", "MCP-CLIENT", "*.JS"])
def test_an_ignore_rule_that_CAN_hide_the_extension_still_abstains(
        rule, tmp_path, monkeypatch):
    """The fail-closed half, which round 16 added: a rule that could hide it wins."""
    home = _home_with_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "extensions" / ".gitignore").write_text(
        f"{rule}\n", encoding="utf-8")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == ["pi-builtin"]


def test_the_extension_as_a_single_JS_file_is_credited(tmp_path, monkeypatch):
    """pi's auto-scan takes `.ts` OR `.js` (`package-manager.js:443`); the scan took `.ts`.

    MEASURED before this: a root holding `extensions/mcp-client.js` (a file pi enumerates)
    answered `pi_mcp_client_installed() -> False`, so `onboard` wrote the BUILT-IN's layer
    beside the extension's still-live one — two live declarations, the shape
    `_other_active_declaration` exists to prevent and cannot warn about.
    """
    home = tmp_path / "home-js"
    ext = home / ".pi" / "agent" / "extensions"
    ext.mkdir(parents=True)
    (ext / "mcp-client.js").write_text("// installed, JS form\n", encoding="utf-8")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert mcp_selfcheck.pi_mcp_client_installed() is True
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi")] == [
        "mcp-client", "pi-builtin"]


def test_a_GLOBAL_exclusion_matching_the_cwd_relative_subject_disables_the_builtin(
        tmp_path, monkeypatch):
    """pi's GLOBAL subject is `<cwd>/builtin:<name>` relative to the AGENT dir.

    ⛔ MEASURED before this (round 22, P1) — the shape #14904 exists to close, in the
    last arm that still supplied a credit. `~/.pi/agent/settings.json = {"extensions":
    ["!extensions/**"]}` with the session started in `~/.pi/agent/extensions` gives pi
    the subject `extensions/builtin:mcp` (`path.relative` resolves the RELATIVE
    `builtin:mcp` against the process cwd), the exclusion MATCHES, and pi loads no MCP
    loader — while this module answered `pi_builtin_mcp_enabled() is True`,
    `active_loaders("pi") == (pi-builtin,)`, and `onboard` wrote and greened
    `~/.pi/agent/mcp.json`. The global list was offered NO relative subject at all, on
    the stated grounds that the agent dir "is not resolved here" — it was
    (`_pi_agent_dir()`), so the subject had been computable all along.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    extensions = home / ".pi" / "agent" / "extensions"
    extensions.mkdir(parents=True, exist_ok=True)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["!extensions/**"]}), encoding="utf-8")
    monkeypatch.chdir(extensions)
    assert mcp_selfcheck.pi_builtin_mcp_enabled() is False
    assert mcp_selfcheck.active_loaders("pi") == ()
    # …and the same exclusion stays BENIGN from a cwd it cannot match. pi's answer is
    # cwd-dependent, so a blanket disable here would be a false BLOCK — the round 9
    # regression (`onboard` refusing with a remedy the user already satisfied).
    monkeypatch.chdir(tmp_path)
    assert mcp_selfcheck.pi_builtin_mcp_enabled() is True


@pytest.mark.parametrize("token", ["!../**", "!../*", "!../builtin:mcp",
                                   "-../builtin:mcp"])
def test_a_parent_stepping_token_disables_the_builtin(token, tmp_path, monkeypatch):
    """A `..`-bearing GLOBAL token is UNDECIDED, and undecided never credits.

    ⛔ THIS FIXTURE IS THE GLOBAL LIST, AND ITS JUSTIFICATION USED TO BE THE PROJECT
    MEASUREMENT (round 22, P2). It writes `<home>/.pi/agent/settings.json`, so the
    subject set is the basename plus `<cwd>/builtin:<name>` — NOT the project list's
    `../builtin:mcp`. The disable here comes from the documented abstention
    (`_pi_override_spans_parent`: a token that steps out of its base directory may
    match a subject computed at a SESSION cwd `onboard` cannot know — the module
    computes only the cwd it runs in — and undecided is never evidence the
    builtin runs), NOT from a match.

    ⛔ MEASURED with pi's own bundled minimatch (v10, and identical with `{dot:true}`):
    with `cwd=<home>` and the agent dir `<home>/.pi/agent`, pi's subjects are
    `../../builtin:mcp` (the cwd-relative one), `builtin:mcp` and `builtin:mcp`
    (basename and path) — and NONE of these four tokens matches ANY of them. pi leaves
    the builtin ENABLED for all four, so this fixture pins FOUR over-blocks, not one
    match plus three. `!../**` is ALSO over-matched by this module's own translator
    (`_pi_override_matches('../**', '../../builtin:mcp')` is `True` where pi is `False`,
    because `_glob_to_regex` has no `..`-segment rule); the other three are abstention
    only. Both directions are fail-closed.

    ⛔ AN EARLIER CUT OF THIS DOCSTRING ASSERTED "`!../**` matches and the other three
    do NOT" — a mis-measurement that replaced the one it was written to correct. The
    correction-of-the-correction is recorded here because a `⚠️ CORRECTED` marker
    records that the text CHANGED, never that the change was right (#14933 round 22).

    The project-list measurement (`../builtin:mcp`) is a DIFFERENT list: it is pinned by
    `test_the_PROJECT_subject_set_is_the_parent_stepping_form` below, and — unlike these
    four — its `+`/`-` spelling of that subject is an EXACT match rather than an
    abstention. ⛔ AN EARLIER CUT SAID "where all four DO match … pinned by the project
    fixtures below": there is no fixture that writes a `../` token into a project
    settings file, and only `+../builtin:mcp` would distinguish the two arms at all
    (round 24 review, P2).

    ⛔ `_pi_builtin_cwd_subject` does not make this list's answer cwd-INDEPENDENT: the
    global subject is a function of where the session starts, exactly as it is for pi.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": [token]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled() is False
    assert mcp_selfcheck.active_loaders("pi") == ()


def test_the_PROJECT_subject_set_is_the_parent_stepping_form():
    """The two lists' BUILTIN subject sets, which is what the round-22/23 prose cites.

    ⛔ THIS IS THE PIN THE SIBLING DOCSTRINGS REFER TO (round 24 review, P2 — they
    claimed one that did not exist). The PROJECT list's `baseDir` is `<cwd>/.pi`, so its
    relative subject is `../builtin:<name>`: a `+../builtin:mcp` there is an EXACT
    force-include and a `-../builtin:mcp` an exact force-exclude. The GLOBAL list must
    NOT be offered that spelling UNCONDITIONALLY — its own relative subject is computed by
    `_pi_builtin_cwd_subject`, and handing it the project spelling on every box made a
    global `+../builtin:mcp` force-include a builtin pi leaves excluded (a false green).
    ⛔ The two sets DO coincide at `cwd = dirname(agentDir)` (e.g. `~/.pi`), where the
    computed global subject is `../builtin:mcp` — and pi force-includes it there too, so
    that case is correct rather than the bug this pin exists for (round 25 review, P2).
    """
    assert mcp_selfcheck._pi_builtin_subjects("builtin:mcp", project=True) == (
        "builtin:mcp", "../builtin:mcp")
    assert mcp_selfcheck._pi_builtin_subjects("builtin:mcp", project=False) == (
        "builtin:mcp",)


def test_a_benign_exclusion_still_leaves_the_builtin_enabled(tmp_path, monkeypatch):
    """The other direction: a `!` that cannot name it must not uncredit it (round 9)."""
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["!**/*.test.ts"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled() is True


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
    assert any("no MCP loader could be CREDITED" in r for r in result.refusals), result.refusals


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
    import os
    import sys

    _home_without_extension(tmp_path, monkeypatch)
    bin_dir = tmp_path / "bridge-bin"
    bin_dir.mkdir()
    bridge = bin_dir / "tortoise-mcp-bridge"
    bridge.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    bridge.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    harness_onboard.write_config("pi", project, scope="auto")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.RESOLVES_UNPROBED, verdict.line()
    assert verdict.loader == "pi-builtin"
    assert str(Path(verdict.source).name) == "mcp.json"
    assert verdict.tier == mcp_selfcheck.TIER_NONE


def test_a_fleet_box_still_resolves_through_the_extension(project, tmp_path,
                                                          monkeypatch):
    """The fleet's own shape is unchanged: extension layer, `mcp-client`, tiered."""
    import os
    import sys

    _home_with_extension(tmp_path, monkeypatch)
    bin_dir = tmp_path / "bridge-bin"
    bin_dir.mkdir()
    bridge = bin_dir / "tortoise-mcp-bridge"
    bridge.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    bridge.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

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
    """No harness is left with paths and no loader — graded against an INDEPENDENT table.

    ⛔ THE FIRST CUT OF THIS TEST COULD NOT FAIL. It compared
    `HARNESS_CONFIG_PATHS` with `HARNESS_LOADERS`, and the former is DERIVED from
    the latter (`_union_layers`, a few lines above its declaration), so it compared a
    derivation with itself — the exact "a harness left with paths and no loader"
    class its docstring named was structurally unreachable, and the `durations:` row
    in `config/ci-surfaces.yml` cited it as coverage. `harness_onboard.INSTRUCTION_FILES`
    is maintained SEPARATELY (it is the list of harnesses the CLI actually installs
    for), so crossing THAT table with `HARNESS_LOADERS` can fail, and does the moment a
    harness is added to the installer without a loader model.
    """
    from tortoise.harness_onboard import INSTRUCTION_FILES

    missing = sorted(set(INSTRUCTION_FILES) - set(mcp_selfcheck.HARNESS_LOADERS))
    assert not missing, (
        f"the installer knows these harnesses and the loader model does not: {missing}"
        " — that is a harness whose config path would be written with no knowledge of"
        " which loader reads it")
    for harness, loaders in mcp_selfcheck.HARNESS_LOADERS.items():
        assert loaders, f"{harness}: declared with NO loader at all"
        for loader in loaders:
            assert loader.project or loader.user, (
                f"{harness}/{loader.name}: a loader that reads NO layer is a loader "
                "the installer can never target")
            for rel in loader.user:
                assert rel.startswith("~"), (
                    f"{harness}/{loader.name}: a USER layer must be home-relative "
                    f"(`~`), got {rel!r}")
            for rel in loader.project:
                assert not rel.startswith(("/", "~")), (
                    f"{harness}/{loader.name}: a PROJECT layer must be relative to "
                    f"the project, got {rel!r}")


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


# ── 5 · project trust is a RECORD pi keeps, not an unknowable ─────────────
#
# The ABSTENTION was correct in direction and wrong in fact: `project-not-trusted`
# said the decision "cannot be observed" while pi writes it to
# `~/.pi/agent/trust.json` (`docs/security.md` §"Project trust"). Measured on a repo
# `pi mcp list` reported as `connected … (direct, project)`, `classify` still
# answered `project-not-trusted` on EVERY run, and `tortoise onboard --harness pi
# --scope project` exited 3 without writing the MCP-first instructions — a class
# with a remedy that cannot clear it, which is the dead end #14904 exists to remove.

def _write_project_layer(project: Path) -> None:
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": harness_onboard.bridge_entry(
            harness="pi", loader="pi-builtin")}}), encoding="utf-8")


def _trust_store(home: Path, mapping: dict[str, bool]) -> None:
    (home / ".pi" / "agent" / "trust.json").write_text(
        json.dumps(mapping), encoding="utf-8")


def _default_trust(home: Path, value: str) -> None:
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"defaultProjectTrust": value}), encoding="utf-8")


def test_a_SAVED_trust_decision_greens_the_project_layer(
        project, tmp_path, monkeypatch):
    """The decision pi recorded is READ — so a trusted project is not an abstention."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    _trust_store(home, {str(project.resolve()): True})
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status != mcp_selfcheck.PROJECT_NOT_TRUSTED, verdict.line()
    assert verdict.loader == "pi-builtin", (
        "the trusted project layer IS the layer this loader reads — the verdict must "
        f"resolve through it rather than abstain: {verdict.line()}")


def test_the_saved_trust_decision_is_resolved_by_NEAREST_ANCESTOR(
        project, tmp_path, monkeypatch):
    """Nearest ancestor wins, as pi resolves it — asked of the LOOKUP, not of classify.

    ⛔ THE FIRST TWO CUTS OF THIS TEST PINNED NOTHING. The first put its child under
    its own `.git` (so the layer never resolved and the trust gate never ran); the
    second relied on `classify` resolving the repo-root layer from a subdirectory,
    which is TRUE FOR `mcp-client` AND FALSE FOR pi's built-in — the built-in joins
    the cwd with no walk-up, so from `<repo>/nested` it reads `<repo>/nested/.pi/mcp.json`
    and a `True` on the ancestor changes nothing it loads. The ancestor rule is a
    property of the STORE LOOKUP, so that is what this asserts.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    child = project / "nested" / "deeper"
    child.mkdir(parents=True)
    _trust_store(home, {str(project.resolve()): True})
    assert mcp_selfcheck.pi_saved_project_trust(child) is True, (
        "a decision saved on a parent folder covers the repo beneath it")

    # A NEARER decision overrides the ancestor — in both directions.
    _trust_store(home, {str(project.resolve()): True,
                        str((project / "nested").resolve()): False})
    assert mcp_selfcheck.pi_saved_project_trust(child) is False


def test_the_BUILTIN_project_layer_does_NOT_walk_up(project, tmp_path, monkeypatch):
    """pi joins the cwd directly, so a subdirectory session reads a DIFFERENT file.

    ⛔ THE FALSE GREEN THIS CLOSES: the entry sat at `<repo>/.pi/mcp.json`, the project
    was trusted, and `classify(project_dir=<repo>/sub)` resolved THAT file and could go
    `ok` on `--live` — while pi started in `<repo>/sub` reads `<repo>/sub/.pi/mcp.json`
    (absent) and connects nothing. `mcp-client` DOES walk up; the two loaders are
    modelled separately for exactly this reason.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    sub = project / "sub"
    sub.mkdir()
    _write_project_layer(project)
    _trust_store(home, {str(project.resolve()): True})
    verdict = mcp_selfcheck.classify("pi", project_dir=sub)
    assert verdict.status != mcp_selfcheck.OK, (
        f"the built-in does not walk up, so this entry is NOT read from `sub`: {verdict.line()}")
    assert str((project / ".pi" / "mcp.json").resolve()) not in [
        str(Path(p).resolve()) for p in verdict.configs_read], (
        f"the repo-root layer must not even be READ from a subdirectory: {verdict.configs_read}")


def test_an_UNTRUSTED_project_layer_does_not_HIDE_the_user_layer(
        project, tmp_path, monkeypatch):
    """pi drops the gated PROJECT layer wholesale and still reads its USER layer.

    ⛔ The pre-fix verdict said "the ONLY `tortoise` entry is in <project layer> … the
    tools are NOT present" — two false statements when the same entry also sits in
    `~/.pi/agent/mcp.json`, which pi reads unconditionally — and prescribed
    `--scope user`, which wrote nothing because that file was already correct.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": harness_onboard.bridge_entry(
            harness="pi", loader="pi-builtin")}}), encoding="utf-8")
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status != mcp_selfcheck.PROJECT_NOT_TRUSTED, verdict.line()
    assert "~/.pi/agent/mcp.json" in verdict.source or "agent/mcp.json" in verdict.source, (
        f"the USER layer is what pi reads here: {verdict.line()}")


def test_a_PROJECT_VENDORED_extension_is_credited_only_when_trusted(
        project, tmp_path, monkeypatch):
    """pi gates `.pi/extensions` on project trust — crediting it writes an unread file.

    ⛔ Without this, a repo vendoring `.pi/extensions/mcp-client` made `--scope auto`
    write `<repo>/.mcp.json` for a loader pi skips in an untrusted project, and the
    verifier then read its own write back — the #14904 shape itself.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    ext = project / ".pi" / "extensions" / "mcp-client"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// vendored\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
        "an untrusted project's extension is not loaded by pi")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == ["pi-builtin"]

    _trust_store(home, {str(project.resolve()): True})
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True, (
        "a TRUSTED project's extension IS loaded — the gate must not block it")


def test_enabled_false_is_a_DOWN_class_not_a_green(project, tmp_path, monkeypatch):
    """`enabled: false` is how pi records "keep this server, do not connect it".

    ⛔ Harmless while the verifier only read `mcp-client`'s files (which honour no
    `enabled` key); not harmless once it is steered at `~/.pi/agent/mcp.json`, where
    the key is authoritative and `/mcp` writes exactly this when a user disables a
    server.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    entry = harness_onboard.bridge_entry(harness="pi", loader="pi-builtin")
    entry["enabled"] = False
    (home / ".pi" / "agent" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()
    assert verdict.exit_code == 1 and not verdict.ok, (
        f"a disabled server is a DOWN, not an abstention: {verdict.line()}")
    assert "enabled" in verdict.detail

    # THE OTHER LOADER IGNORES THE KEY, so the same field must not red there.
    assert mcp_selfcheck._entry_disabled_by_its_loader(
        "pi", project, {"enabled": False}) is not None, (
        "the built-in honours it — this is the arm the test above pins")
    home2 = _home_with_extension(tmp_path, monkeypatch)
    (home2 / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    (home2 / ".pi" / "agent" / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"url": "https://example.invalid/mcp",
                                     "enabled": False}}}), encoding="utf-8")
    ext_verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert ext_verdict.status != mcp_selfcheck.ENTRY_DISABLED, (
        "`mcp-client` honours no `enabled` key — reporting DOWN there is a false block: "
        f"{ext_verdict.line()}")


def test_a_DENIED_trust_decision_says_DENIED_and_names_the_remedy_that_clears_it(
        project, tmp_path, monkeypatch):
    """A denial is not an unobservable: the remedy is to clear it, and it says so."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    _trust_store(home, {str(project.resolve()): False})
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PROJECT_NOT_TRUSTED, verdict.line()
    assert "DENIES" in verdict.detail, verdict.detail
    assert "/trust" in verdict.fix and "--scope user" in verdict.fix, verdict.fix


def test_the_global_default_trust_setting_is_read_both_ways(
        project, tmp_path, monkeypatch):
    """`defaultProjectTrust: "always"` is a decision; `"never"` is the other one."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    _default_trust(home, "always")
    always = mcp_selfcheck.classify("pi", project_dir=project)
    assert always.status != mcp_selfcheck.PROJECT_NOT_TRUSTED, always.line()

    _default_trust(home, "never")
    never = mcp_selfcheck.classify("pi", project_dir=project)
    assert never.status == mcp_selfcheck.PROJECT_NOT_TRUSTED, never.line()
    assert "DENIES" in never.detail, never.detail


def test_ASK_and_an_unreadable_store_both_stay_ABSTENTIONS(
        project, tmp_path, monkeypatch):
    """Fail-closed: no evidence is `None`, never a green and never a denial."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    assert mcp_selfcheck.pi_project_trust(project) is None
    assert mcp_selfcheck.classify(
        "pi", project_dir=project).status == mcp_selfcheck.PROJECT_NOT_TRUSTED

    _default_trust(home, "ask")
    assert mcp_selfcheck.pi_project_trust(project) is None
    assert mcp_selfcheck.classify(
        "pi", project_dir=project).status == mcp_selfcheck.PROJECT_NOT_TRUSTED

    (home / ".pi" / "agent" / "trust.json").write_text("{not json", encoding="utf-8")
    assert mcp_selfcheck.pi_project_trust(project) is None, (
        "a MALFORMED store is an absence of evidence — a parse failure must never "
        "decide trust in either direction")


def test_project_scope_no_longer_reports_the_trust_class_on_a_trusted_box(
        project, tmp_path, monkeypatch):
    """`--scope project` used to be REFUSED by the trust class on a trusted box.

    ⛔ THIS PINS THE REFUSAL CLASS, NOT THE INSTRUCTION WRITE. The live probe is
    opted out (`live=False`), so the verdict stays `resolves-unprobed` and the
    instructions are still withheld — by THAT class, which is the honest one. What
    the finding measured was the trust class making `verdict.ok` false by
    construction, so the two are told apart here rather than conflated.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    out = harness_onboard.onboard(
        harness="pi", project_dir=project, scope="project", live=False,
        instructions=True)
    assert out.verdict.status != mcp_selfcheck.PROJECT_NOT_TRUSTED, out.verdict.line()
    assert "project-not-trusted" not in json.dumps(out.refusals), out.refusals


def test_a_BOOLEAN_defaultProjectTrust_is_NOT_a_decision(
        project, tmp_path, monkeypatch):
    """⛔ pi reads `true` as `"ask"`, so reading the JSON type would FALSE-GREEN.

    pi's schema types this setting as `"ask" | "always" | "never"` and its reader
    is `value === "always" || value === "never" ? value : DEFAULT` — a `true` is
    therefore `"ask"` to pi, and a verdict that treated it as PROVEN trust would
    green a project layer pi then skips (the #14904 class, in this branch's own
    code).
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    for bad in (True, False):
        (home / ".pi" / "agent" / "settings.json").write_text(
            json.dumps({"defaultProjectTrust": bad}), encoding="utf-8")
        assert mcp_selfcheck.pi_default_project_trust() is None, (
            f"`defaultProjectTrust: {bad}` means `ask` to pi — read it as a decision "
            "and the project layer greens on a box where pi asks")
        assert mcp_selfcheck.pi_project_trust(project) is None
        assert mcp_selfcheck.classify(
            "pi", project_dir=project).status == mcp_selfcheck.PROJECT_NOT_TRUSTED


def test_a_store_pi_would_REJECT_cannot_give_proven_trust(
        project, tmp_path, monkeypatch):
    """pi THROWS on a store with any non-bool value and reads nothing from it.

    `readTrustFile` validates EVERY value (`true`/`false`/`null`) before returning,
    and `ProjectTrustStore.get()` propagates the error — measured: `pi mcp list`
    prints `Invalid trust store … must be true, false, or null`. Skipping bad KEYS
    left this directory's `true` usable, so a corrupt store read as proven trust.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    _trust_store(home, {str(project.resolve()): True, "/some/other": "yes"})
    assert mcp_selfcheck.pi_saved_project_trust(project) is None, (
        "pi rejects the WHOLE store it cannot validate, so no key in it is evidence")
    assert mcp_selfcheck.classify(
        "pi", project_dir=project).status == mcp_selfcheck.PROJECT_NOT_TRUSTED


def test_a_NULL_entry_is_skipped_not_treated_as_a_decision(
        project, tmp_path, monkeypatch):
    """pi's "Trust parent folder" writes `null` for the child — that is not a denial."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _write_project_layer(project)
    _trust_store(home, {str(project.resolve()): None,
                        str(project.parent.resolve()): True})
    assert mcp_selfcheck.pi_saved_project_trust(project) is True, (
        "a `null` child entry defers to its ancestor, as pi's nearest-ancestor walk "
        "skips a value that is not a decision")


def test_a_SUBDIRECTORY_install_writes_where_that_session_READS(
        project, tmp_path, monkeypatch):
    """The write walk is the LOADER's walk, not the repo's.

    ⛔ pi's built-in joins the cwd, so an install run from `<repo>/sub` must write
    `<repo>/sub/.pi/mcp.json` — writing the repo-root file leaves the entry unread by
    the very session the install was run from, and the verdict then reports that file
    as read.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    sub = project / "sub"
    sub.mkdir()
    _trust_store(home, {str(project.resolve()): True})
    result = harness_onboard.write_config("pi", sub, scope="project")
    wrote = " ".join(result.wrote)
    assert str(project / ".pi" / "mcp.json") not in wrote, (
        f"the repo-root layer is NOT read from `sub` by this loader: {result.wrote}")
    assert (sub / ".pi" / "mcp.json").exists(), (
        f"the install must write the cwd's own layer: wrote={result.wrote}")


# ── 6 · what the loader DOES with the entry: replace, disable, reject ──────
#
# Round 4 of review found the verifier still manufacturing configs pi never loads:
# it field-merged a REPLACE-mode loader, named the wrong file for a project-layer
# `enabled: false` override, and greened values pi's validator drops the entry over.

def test_the_BUILTIN_replaces_the_user_entry_whole(project, tmp_path, monkeypatch):
    """`A project entry replaces a user-level entry with the same name` (pi docs).

    ⛔ THE MEASURED FALSE GREEN: credentials in `~/.pi/agent/mcp.json`, a bare
    `{"url"}` in `.pi/mcp.json` (the documented split). Field-merging them inherited
    the user file's `headers`, so the verdict said the entry "carries a credential"
    and a `--live` probe sent a bearer pi never sends — `ok` on an install that 401s.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp",
            "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"url": "https://api.example.invalid/mcp"}}}),
        encoding="utf-8")

    _source, entry, _read, _status = mcp_selfcheck.read_entry(
        "pi", project_dir=project)
    assert entry is not None and "headers" not in entry, (
        "pi REPLACES the user entry with the project one — inheriting `headers` grades "
        f"a config it never loads: {entry}")
    # ⛔ AND THE PROBE MUST NOT BORROW THE SHELL'S KEY. `_entry_declares_credential`
    # is the switch that keeps a probe from sending a bearer the config never
    # declares — the false PASS F6 of the #14617 review, one loader over.
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert mcp_selfcheck._entry_declares_credential(
        "pi", verdict, project) is False, (
        "pi replaces the entry, so no header is sent and the probe must not send one")


def test_a_project_override_of_enabled_false_names_the_PROJECT_layer(
        project, tmp_path, monkeypatch):
    """`/mcp` → "Disable in this project" writes the override in `.pi/mcp.json`.

    ⛔ The pre-fix verdict named `~/.pi/agent/mcp.json` (which does not say it) and its
    remedy edited that file — inert in both scope arms, so the class could not be
    cleared. The path must be the layer that DECLARED the value.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": harness_onboard.bridge_entry(
            harness="pi", loader="pi-builtin")}}), encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"enabled": False}}}), encoding="utf-8")

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()
    assert ".pi/mcp.json" in verdict.detail, verdict.detail
    assert str(project / ".pi" / "mcp.json") in verdict.fix, (
        f"the remedy must name the file that carries the override: {verdict.fix}")


def test_a_value_pi_REJECTS_is_a_DOWN_not_a_green(project, tmp_path, monkeypatch):
    """pi's validator DROPS the whole entry on ANY field it rejects — not two of them.

    ⛔ `enabled: "false"` / `0` / `"no"` and `timeout: 0` all classified
    `resolves-unprobed` — green-able with `--live` — while pi registers no server.

    ⛔ AND SO DID EVERY RULE THE HAND-COPIED DOWN PATH OMITTED (review round: P1).
    The path re-tested only `enabled`/`timeout` while `_entry_validation_error`
    models nine; a typo in the EAGER field — `exposure: "direkt"` — made pi drop the
    entry and register no server, while `mcp-status --live` printed `OK … 26 tools
    registered` and exited 0. That is #14904's tool-less agent one field over, so the
    table below is one bad value per modelled rule and the assertion is the STATUS,
    not the presence of a DOWN path for two of them.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    cases = [
        ("enabled", "false"), ("enabled", 0), ("enabled", "no"),
        ("timeout", 0), ("timeout", -5), ("timeout", "30"),
        ("exposure", "direkt"), ("exposure", 1),
        ("toolExposure", {"x": "nope"}), ("toolExposure", "direct"),
        ("description", 7), ("args", "nope"), ("cwd", 5),
        ("env", {"A": 1}), ("type", "sse"),
        # ⛔ `null` IS PRESENT TO pi (round 6, P1). Every pi guard is
        # `x !== undefined`, which `null` satisfies, while a `.get(...)` /
        # `is not None` mirror read it as ABSENT and graded the entry as live. `null`
        # is what any serializer emits for an unset optional field.
        ("type", None),
        ("args", None),
    ]
    # ⛔ `null` IS PRESENT TO pi (round 6, P1): every pi guard is `x !== undefined`,
    # which `null` satisfies, while a `.get(...)` / `is not None` mirror read it as
    # ABSENT and graded the entry as live. `null` is what any serializer emits for an
    # unset optional field. These are on a STDIO entry because `type`/`args` are the
    # fields pi validates on that branch — `oauth` only exists on the http branch and
    # is covered by the oauth arm below.
    for field, bad in cases:
        entry = harness_onboard.bridge_entry(harness="pi", loader="pi-builtin")
        entry[field] = bad
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status == mcp_selfcheck.ENTRY_INVALID, (
            f"pi drops the entry on `{field}: {bad!r}` — got {verdict.line()}")
        assert verdict.exit_code == 1 and not verdict.ok

    # ⛔ A FEW SHAPES ARE DOWN BY AN EARLIER CLASS, and that is NOT a pass: the entry
    # is classified as an HTTP/transport shape before the validator runs, so the class
    # differs while the verdict is still DOWN at exit 1. Asserting ENTRY_INVALID for
    # these would pin an ORDER the module never promised; asserting nothing would
    # leave the green-able class uncovered.
    # ⛔ `str.startswith(("http://", "https://"))` WAS NOT A MIRROR of pi's
    # `URL.canParse` + protocol (round 5, P1). Every spelling below is REJECTED by
    # pi's `new URL()` and was ACCEPTED by the prefix test, so the entry pi DROPS
    # graded as a loadable config: measured `resolves-unprobed` (exit 3) and then
    # `OK … tools registered` under `--live`. The CLASS here is `no-credential`
    # rather than `entry-invalid` because an entry declaring `url` is classified as an
    # HTTP shape BEFORE the validator runs — the order is not promised, the DOWN is.
    # A shape pi accepts is covered in the LEGAL table of the oauth arm below.
    # ⛔ A PURE URL ENTRY, with a credential so the credential arm cannot mask the
    # verdict: `{type: "stdio", command: …}` makes pi IGNORE `url` entirely (its
    # validator only looks at `url` when `type` is absent/http/streamable-http), so
    # setting `url` on the stdio bridge entry grades a shape pi accepts.
    for bad in ("ftp://example.test/mcp", "not-a-url", "https://", "http://",
                "https://:8000/mcp", "http://localhost:abc/mcp",
                "https:// example.test/mcp"):
        entry = {"url": bad, "headers": {"Authorization": "Bearer t"}}
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.exit_code == 1 and not verdict.ok, (
            f"pi cannot load `url: {bad!r}` — got {verdict.line()}")
        assert verdict.status == mcp_selfcheck.ENTRY_INVALID, (
            f"pi DROPS `url: {bad!r}` — got {verdict.line()}")

    # The same entry with a LEGAL eager value is NOT rejected — the arm grades the
    # value, not the field's presence: `exposure` is exactly what this lane WRITES.
    for good in ("direct", "deferred", "codemode", "hidden"):
        entry = harness_onboard.bridge_entry(harness="pi", loader="pi-builtin")
        entry["exposure"] = good
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status != mcp_selfcheck.ENTRY_INVALID, (
            f"`exposure: {good!r}` is legal — got {verdict.line()}")


def test_settings_and_extensions_are_resolved_at_the_CWD(project, tmp_path, monkeypatch):
    """pi joins the WORKING DIRECTORY for `.pi/settings.json` and `.pi/extensions`.

    ⛔ Round 3 fixed the cwd-join for `.pi/mcp.json` only; the other two were still
    read at the git root, so from `<repo>/sub` a repo-root `-builtin:mcp` produced
    `no-loader` and a REFUSED install on a box whose built-in runs at that cwd, and a
    repo-root vendored `mcp-client` was credited to a session that cannot load it.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    sub = project / "sub"
    sub.mkdir()
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")

    assert mcp_selfcheck.active_loaders("pi", sub), (
        "a repo-root settings file is NOT read by a session started in `sub`")
    assert mcp_selfcheck.active_loaders("pi", project) == (), (
        "at the repo root the same file IS read")

    ext = project / ".pi" / "extensions" / "mcp-client"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// vendored\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(sub) is False, (
        "the vendored extension lives at the repo root; `sub` loads `sub/.pi/extensions`")


def test_a_project_OVERRIDE_inherits_the_base_and_keeps_it_LIVE(
        project, tmp_path, monkeypatch):
    """An entry with NO transport OVERRIDES the user server; it does not replace it.

    ⛔ THIS IS THE REGRESSION THE FIRST REPLACE MODEL INTRODUCED. pi's `isOverride()`
    is `command === undefined && url === undefined && type === undefined`, and that
    arm applies only `enabled`/`exposure`/`toolExposure`, keeping \"the rest, including
    `env`, `headers`, and `auth`\" (`docs/mcp.md:34`). Replacing unconditionally made
    `classify` answer `command-missing` — \"the harness cannot load it\" — about a
    server `pi mcp list` reports as loaded, and the installer then rewrote the
    override away.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp",
            "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)

    for override in ({"enabled": True}, {"exposure": "direct"},
                     {"enabled": True, "exposure": "direct"}):
        (project / ".pi" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": override}}), encoding="utf-8")
        verdict = mcp_selfcheck.classify("pi", project_dir=project)
        assert verdict.status != mcp_selfcheck.ENTRY_ABSENT, (
            f"an override with no transport still names a server pi loads: {verdict.line()}")
        assert verdict.status != mcp_selfcheck.PROJECT_NOT_TRUSTED, verdict.line()
        _source, entry, _read, _status = mcp_selfcheck.read_entry(
            "pi", project_dir=project)
        assert entry is not None and entry.get("url") == "https://api.example.invalid/mcp", (
            f"the base transport must be INHERITED by an override, got {entry}")
        for key, value in override.items():
            assert entry.get(key) == value, f"the override `{key}` must be applied: {entry}"
        # ... and a credential the override did not set is still inherited, which is
        # exactly what the replacement arm must NOT do for a transport-declaring entry.
        assert "headers" in entry


def test_a_REJECTED_override_value_leaves_the_base_LIVE(project, tmp_path, monkeypatch):
    """pi validates `{...base, ...override}` and KEEPS THE BASE when it refuses.

    ⛔ `servers.set(...)` is never reached on a validation error, so a bad `enabled`
    in a project override does not remove the server: the earlier text asserted "pi
    drops the whole entry, so the tools are NOT present" about a server pi still
    connected.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"url": "https://api.example.invalid/mcp"}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": {"enabled": "false"}}}), encoding="utf-8")
    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status not in (mcp_selfcheck.ENTRY_INVALID,
                                  mcp_selfcheck.ENTRY_DISABLED), (
        f"the override simply fails to apply; the base entry is still live: {verdict.line()}")


def test_an_override_with_an_EXTRA_key_applies_NOTHING(project, tmp_path, monkeypatch):
    """pi refuses the whole override and KEEPS THE BASE — atomically.

    ⛔ Applying key by key lost the only evidence a server was off. Measured shape: a
    user entry with `enabled: false` (plus a credential), and a project override
    `{"enabled": true, "description": …}`. pi logs "an override can only set enabled,
    exposure, toolExposure" and never reaches `servers.set`, so the server stays
    DISABLED; the verifier applied `enabled: true` and answered `resolves-unprobed`.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp",
            "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"},
            "enabled": False}}}), encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"enabled": True, "description": "turn it on"}}}),
        encoding="utf-8")

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, (
        "the override is REFUSED whole, so the base stays disabled: " + verdict.line())
    assert str(project / ".pi" / "mcp.json") not in verdict.detail, (
        "`enabled` was declared by the USER file, and that is the file to name: "
        + verdict.detail)


def test_an_override_with_a_REJECTED_value_applies_NOTHING(project, tmp_path, monkeypatch):
    """Same atomicity for a value pi rejects while the rest is legal."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp", "enabled": False}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    for override in ({"enabled": True, "exposure": "bogus"},
                     {"enabled": True, "toolExposure": 3}):
        (project / ".pi" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": override}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, (
            f"`{override}` is refused whole by pi, so the base stays disabled: "
            + verdict.line())


def test_a_REJECTED_project_entry_leaves_the_user_entry_LIVE(project, tmp_path, monkeypatch):
    """A transport-declaring project entry pi REJECTS does not remove the user server.

    ⛔ `servers.set` is never reached on a validation error, so the entry already in the
    map survives. Adopting the rejected project entry read a working install as
    `no-credential` / `command-missing` / `entry-invalid`, with a fix aimed at the
    project file — a false DOWN plus a dead end.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp",
            "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    for bad in ({"url": "not-a-url"},
                {"url": "https://ok.invalid/mcp", "enabled": "false"},
                {"url": "https://ok.invalid/mcp", "type": "sse"},
                {"command": "curl", "args": "not-an-array"},
                {"url": "https://ok.invalid/mcp", "headers": {"A": 1}}):
        (project / ".pi" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": bad}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status not in (mcp_selfcheck.ENTRY_ABSENT,
                                      mcp_selfcheck.ENTRY_INVALID,
                                      mcp_selfcheck.ENTRY_DISABLED), (
            f"pi keeps the USER entry for a rejected project entry {bad}: {verdict.line()}")
        assert "agent/mcp.json" in (verdict.source or ""), (
            f"the USER file is what pi loads: {verdict.line()}")


def test_an_override_does_not_re_attribute_the_base_fields(project, tmp_path, monkeypatch):
    """Provenance survives the override arm: the remedy must name the right file."""
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://api.example.invalid/mcp", "enabled": False}}}),
        encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"tortoise": {"exposure": "direct"}}}), encoding="utf-8")

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.ENTRY_DISABLED, verdict.line()
    assert ".pi/agent/mcp.json" in verdict.fix, (
        "`enabled: false` lives in the USER file; naming the override file makes the "
        f"remedy inert: {verdict.fix}")


def test_ANY_path_form_override_token_DELEGATES_to_the_builtin(project, tmp_path, monkeypatch):
    """We do not reproduce pi's resource matcher — an override token means "not creditable".

    ⛔ FIVE REVIEW ROUNDS TRIED TO REPRODUCE IT AND EACH WAS WRONG ABOUT THE NEXT SHAPE
    (`!**`, `!extensions/**`, `+extensions/<name>` with no `/index.ts`, the project
    root's own list, absolute and `~` forms, minimatch's `/`-crossing). pi resolves
    `!`/`+`/`-` with `minimatch` against the resolved file path, its basename and the
    absolute path under a per-root `baseDir`; every miss in the CREDIT direction is
    #14904 itself — write a file the running loader never opens, then green it.

    So the contract is the safe one, not the clever one: ONE override token anywhere in
    the settings and THIS EXTENSION is not credited, so `tortoise onboard` targets the
    BUILT-IN loader — whose file pi reads unless ITS OWN token says otherwise. The
    install still works, through a loader we can prove, and nothing is ever written for
    a loader we merely guessed at. The cost is a false `loader-ignores-file` DOWN in the
    honest direction when an UNRELATED extension is switched off, which is visible and
    cannot produce a green.

    ⚠️ **NARROWED FOR THE BUILTIN** (round 9, P1 — a DELIBERATE change to the blanket
    rule this test used to pin). The delegation half above is unchanged. What changed is
    the BUILTIN's own answer: it used to be "any `!` token ⇒ the built-in is not
    creditable either", and MEASURED that turned a benign exclusion into a dead end —
    `{"extensions": ["!**/*.test.ts"]}` (a pattern pi's own minimatch cannot match
    against `builtin:mcp`) emptied `active_loaders`, so `tortoise onboard --harness pi`
    REFUSED ITSELF with "keep the built-in MCP support enabled, or install the
    `mcp-client` extension" — a remedy the user had already satisfied — and wrote
    nothing. A refusal whose stated fix is already done is the dead end this module's
    header forbids. So a `!` token now answers for the builtin only when its pattern CAN
    match `builtin:<name>`; every form pi honours (`!**`, `!*`, `!**/*`,
    `!**/builtin:mcp`, `!{builtin,other}:mcp`, `!builtin:@(mcp)`) still decides
    DISABLED, so no green is added — the conversion is a real (small) minimatch, and a
    pattern it cannot translate answers "no match", which is the conservative branch.
    """
    home = _home_with_extension(tmp_path, monkeypatch)   # extension ON DISK
    for tokens in (["-extensions/mcp-client/index.ts"],
                   ["!extensions/mcp-client/index.ts"],
                   ["!**"],
                   ["!*.ts"],
                   ["+extensions/mcp-client"],
                   ["!*/index.ts"],
                   ["-mcp-client"],
                   ["-mcp/other/index.ts"],          # unrelated: still delegated (fail-closed)
                   ["-skills/legacy"]):              # ... and so is a non-extension token
        (home / ".pi" / "agent" / "settings.json").write_text(
            json.dumps({"extensions": tokens}), encoding="utf-8")
        assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
            f"`{tokens}` cannot be resolved here, so the extension must not be credited")
        # …and the shapes that must NOT disable: `{mcp}` keeps its braces LITERAL in
    # minimatch (no comma, no range), and a trailing slash is kept.
    for literal in ("builtin:{mcp}", "builtin:mcp/",
                    # pi's `normalizePath` does NOT collapse `./` — it is pi's own
                    # function, not node's `path.normalize`, and `toPosixPath` is the
                    # identity on POSIX — so these do NOT exclude `builtin:mcp` there.
                    # #14933's round 12 measured node's `path.normalize` instead and
                    # made the mirror DISABLE on all four: a hard refusal of `onboard`
                    # whose remedy the user had already satisfied. Falsified in round 13.
                    "./builtin:mcp", ".//builtin:mcp", "././builtin:mcp",
                    "builtin:mcp/.",
                    # …and a trailing escaped dot is a literal `mcp.`, which misses.
                    "builtin:mcp\\."):
        assert mcp_selfcheck._pi_override_matches(literal, "builtin:mcp") is False, literal

    # ⛔ A `!` TOKEN ANSWERS FOR THE BUILTIN ONLY WHEN ITS PATTERN CAN MATCH IT
        # (round 9 — see the docstring's NARROWED note). pi resolves `!` with
        # minimatch, and `!**`, `!**/*`, `!{a,b}:mcp` and `!builtin:@(mcp)` all exclude
        # `builtin:mcp`; `!extensions/mcp-client/index.ts`, `!*/index.ts` and `!*.ts`
        # cannot (the builtin's resource string is slash-free), so pi keeps the
        # built-in enabled there — and refusing the install on those was a dead end
        # whose remedy the user had already satisfied.
        forced_off = any(
            token.startswith("!")
            and mcp_selfcheck._pi_override_matches(token[1:], "builtin:mcp")
            for token in tokens)
        expected = [] if forced_off else ["pi-builtin"]
        assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == (
            expected), tokens

    # The INSTALLER therefore writes the layer the BUILT-IN reads, never the extension's.
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["!**"]}), encoding="utf-8")
    result = harness_onboard.write_config("pi", project, scope="auto")
    wrote = " ".join(result.wrote)
    assert ".mcp.json" not in wrote.replace(".pi/mcp.json", ""), (
        f"no file may be written for a loader we cannot prove runs: {result.wrote}")

    # No token at all: the extension IS credited (the ordinary fleet box).
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": []}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_a_PADDED_token_is_NOT_an_override__pi_tests_the_RAW_string(project, tmp_path,
                                                                   monkeypatch):
    """`" -builtin:mcp"` is INERT in pi, so it must not disable anything here either.

    ⛔ THE SELECTOR KEPT TRIMMING AFTER THE SUBJECT STOPPED (round 25, P1). pi decides
    what an override IS with `getOverridePatterns`
    (`dist/core/package-manager.js`): `entries.filter(p => p.startsWith("!") ||
    p.startsWith("+") || p.startsWith("-"))` — the RAW string, no trim. A token with a
    leading space or tab is therefore not an override at all and changes nothing.

    `_pi_override_tokens` read the SUBJECT byte-exact (round 11) but still asked
    `text.strip()[:1] in _PI_OVERRIDE_PREFIXES`, so a padded token entered the list and
    `_pi_extension_disabled`'s path-form arm (`token[1:]` = `"-builtin:mcp"`, not
    `builtin:`-scoped) counted it as "an override exists" — the extension was never
    credited. Measured consequences on a box whose `mcp-client` IS running:
    `active_loaders("pi")` = `['pi-builtin']` only, `classify("pi")` DOWN
    `[loader-ignores-file]` about the `.mcp.json` that running extension reads, and —
    with the builtin off by name too — `write_config` REFUSING with "enable … or install
    the `mcp-client` extension", a remedy the user had already satisfied. A false DOWN
    and a dead end, both from one `.strip()` in a SELECTOR.

    Discriminating power: with the selector's `.strip()` restored this test fails on the
    first tuple element (measured: `pi_mcp_client_installed` → False).
    """
    home = _home_with_extension(tmp_path, monkeypatch)   # extension ON DISK
    settings = home / ".pi" / "agent" / "settings.json"
    for padded in (" -builtin:mcp", "\t-builtin:mcp", " !**",
                   " +extensions/mcp-client", "  -mcp-client"):
        settings.write_text(json.dumps({"extensions": [padded]}), encoding="utf-8")
        assert mcp_selfcheck._pi_override_tokens(settings) == [], (
            f"pi tests the RAW string, so {padded!r} is not an override and belongs in "
            "no token list")
        assert mcp_selfcheck.pi_mcp_client_installed(project) is True, (
            f"{padded!r} is inert in pi, so the installed extension stays credited")
        assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
            "mcp-client", "pi-builtin"], padded
    # The unpadded spellings still do what the delegation rule says they do, so the fix
    # cannot be "stop reading overrides": every PATH-FORM token still delegates, while a
    # `builtin:`-scoped one (round 12) is collected and still cannot reach an extension.
    for real in ("-mcp-client", "-mcp/other/index.ts", "+extensions/mcp-client"):
        settings.write_text(json.dumps({"extensions": [real]}), encoding="utf-8")
        assert mcp_selfcheck._pi_override_tokens(settings) == [real], real
        assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
            f"{real!r} IS an override in pi, so the extension must not be credited")
    settings.write_text(json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck._pi_override_tokens(settings) == ["-builtin:mcp"]
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True, (
        "a `builtin:`-scoped token cannot match an extension's file path (round 12)")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "mcp-client"], "the built-in IS off here, and the extension is still credited"


def test_BUILTIN_tokens_are_read_exactly_and_project_overrides_user(
        project, tmp_path, monkeypatch):
    """`-builtin:mcp` is pi's own documented spelling, so it alone IS modelled."""
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck.active_loaders("pi", project) == ()

    # A DIFFERENT builtin's token must not touch it.
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:codemode"]}), encoding="utf-8")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"]

    # pi documents `+builtin:<name>` in PROJECT settings overriding the user setting.
    _trust_store(home, {str(project.resolve()): True})
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "settings.json").write_text(
        json.dumps({"extensions": ["+builtin:mcp"]}), encoding="utf-8")
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"], "a project `+builtin:mcp` overrides the user-level `-builtin:mcp`"


def test_the_TRUST_answer_outranks_loader_ignores_file(project, tmp_path, monkeypatch):
    """A DOWN whose fix is the command the user just ran is a dead end.

    ⛔ Measured shape: a stale `.mcp.json` (its loader not enabled) beside a fresh,
    UNTRUSTED `.pi/mcp.json`. `loader-ignores-file` won and printed "run `tortoise
    onboard --harness pi`" — the command that had just produced the second file. The
    trust abstention is the answer that can actually be acted on, so it is consulted
    first.
    """
    _home_without_extension(tmp_path, monkeypatch)
    (project / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {"url": "https://stale.invalid/mcp"}}}),
        encoding="utf-8")
    _write_project_layer(project)
    verdict = mcp_selfcheck.classify("pi", project_dir=project)
    assert verdict.status == mcp_selfcheck.PROJECT_NOT_TRUSTED, (
        f"the actionable answer is the trust abstention, not a re-run loop: {verdict.line()}")


def test_an_extension_left_ON_keeps_the_BASE_RULE_for_builtin_names(
        project, tmp_path, monkeypatch):
    """`-builtin:mcp` still disables the built-in — the rewrite must not lose it."""
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck.active_loaders("pi", project) == ()




def test_ANY_exclusion_GLOB_leaves_NO_loader_and_refuses(
        project, tmp_path, monkeypatch):
    """`!**` excludes `builtin:mcp` too — pi loads NO MCP extension, so write nothing.

    ⛔ THE FALSE GREEN THIS CLOSES: reading `!` as an exact string credited the builtin
    on `extensions: ["!**"]`, so `tortoise onboard` wrote `~/.pi/agent/mcp.json` and
    greened it while pi had no MCP loader at all. `!` is minimatch against the builtin's
    own resource string (`dist/core/package-manager.js`), so `!**`/`!*`/`!builtin:*` all
    exclude it.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    # ⛔ HARD-CODED, never derived from `_pi_override_matches` (round 10, P1): a test
    # that asks the implementation what it should expect cannot see the class where the
    # implementation is WRONG. `!builtin:[a-z]cp` is the shape that exposed it — pi's
    # minimatch applies it and the translator cannot represent `[a-z]`, so it must
    # answer UNDECIDED and DISABLE, not "no answer" and credit.
    # ⛔ ROUND 11 added the `@(…)` and negation rows: escaping an extglob's alternatives
    # made `builtin:@(mc*)` an exact string that cannot match `builtin:mcp`, so a `!`
    # pattern pi APPLIES answered "no answer" and the builtin stayed CREDITED —
    # `{"extensions": ["!builtin:@(mc*)"]}` wrote and greened `~/.pi/agent/mcp.json` on a
    # box with no MCP loader. `!!**` is minimatch NEGATION of `!**`, which pi applies.
    for glob in ("!**", "!**/*", "!**/builtin:mcp", "!{builtin,other}:mcp",
                 "!builtin:@(mcp)", "!builtin:[a-z]cp", "!builtin:+(mcp)",
                 "!m([!x])", "!builtin:*", "!builtin:@(mc*)", "!builtin:@(*)",
                 "!builtin:@(m*)", "!!**/*.test.ts",
                 # ⛔ A BACKSLASH IS minimatch's ESCAPE, so `builtin:\\mcp` DOES exclude
                 # `builtin:mcp` in pi (measured through pi's own matcher). Rewriting it
                 # to `/` left the builtin CREDITED — #14904 (round 13, P1).
                 "!builtin:\\mcp",
                 # …and a brace RANGE (`{b..n}`, no comma) is expanded by minimatch and
                 # was treated here as the literal alternative `b..n`.
                 "!builtin:{b..n}cp"):
        (home / ".pi" / "agent" / "settings.json").write_text(
            json.dumps({"extensions": [glob]}), encoding="utf-8")
        assert mcp_selfcheck.active_loaders("pi", project) == (), glob
        assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is False, glob
        assert harness_onboard.write_config("pi", project, scope="auto").wrote == [], (
            f"`{glob}` cannot be evaluated here, so no loader is creditable — nothing "
            "may be written")

    # AND THE DOCUMENTED SPELLING IS READ EXACTLY, so a disable it names still disables
    # while the box keeps the builtin when the token names something else.
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:codemode"]}), encoding="utf-8")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"]


def test_an_extension_DIRECTORY_without_an_entry_file_is_not_credited(
        project, tmp_path, monkeypatch):
    """pi loads a subdirectory only with `index.ts`/`index.js`/`pi.extensions`.

    ⛔ A stale `extensions/mcp-client/` holding README/tests credited a loader pi skips,
    and the installer then wrote `.mcp.json` and greened it (#14904 again).
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    stale = home / ".pi" / "agent" / "extensions" / "mcp-client"
    stale.mkdir(parents=True)
    (stale / "README.md").write_text("# stale\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False

    (stale / "index.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True

    (stale / "index.ts").unlink()
    (stale / "package.json").write_text(
        json.dumps({"pi": {"extensions": ["./main.ts"]}}), encoding="utf-8")
    (stale / "main.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_a_LOADABLE_extension_ROOT_shadows_the_nested_extension(
        project, tmp_path, monkeypatch):
    """pi resolves the extensions DIRECTORY first and returns early on a hit.

    ⛔ `collectAutoExtensionEntries` calls `resolveExtensionEntries` on the extensions
    directory itself before scanning subdirectories (`dist/core/package-manager.js`), so
    with `<agentDir>/extensions/index.ts` present pi loads THAT and never reaches
    `extensions/mcp-client/`. Crediting the nested one wrote `.mcp.json` for a loader pi
    does not run — #14904 through the arm that claims to have closed it.
    """
    home = _home_with_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent" / "extensions" / "index.ts").write_text(
        "// root extension\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"]


def test_a_NAMED_directory_with_no_loader_entry_is_not_credited(
        project, tmp_path, monkeypatch):
    """A settings entry must resolve to something pi can LOAD, not merely to something.

    ⛔ THE FALSE GREEN THIS CLOSES, measured end-to-end: `extensions:
    ["~/.pi/agent/vendor/mcp-client"]` over an EMPTY directory made `tortoise onboard`
    write `<repo>/.mcp.json`, report `OK … 1 tools registered`, and write the MCP-first
    instructions — while pi's resolver enabled only `builtin:mcp` and read
    `~/.pi/agent/mcp.json`, which was never written.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    named = home / ".pi" / "agent" / "vendor" / "mcp-client"
    named.mkdir(parents=True)
    settings = home / ".pi" / "agent" / "settings.json"
    settings.write_text(json.dumps({"extensions": [str(named)]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, "an empty dir loads nothing"

    (named / "README.md").write_text("# docs only\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False

    # ⛔ AND AN ENTRY ONE LEVEL DOWN IS NOT CREDITED EITHER. pi descends a named
    # directory, but every child it may skip (ignored, dot-named, `node_modules`, deeper
    # than one level) is a membership rule this module does not reproduce — and a
    # descent that gets one wrong credits a loader pi skips. Fail-closed false DOWN, by
    # design (review round 20).
    (named / "src").mkdir()
    (named / "src" / "index.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False

    # The ENTRY ITSELF is what makes it creditable.
    (named / "index.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True
    assert next(iter(mcp_selfcheck.active_loaders("pi", project))).name == "mcp-client"


def test_the_AUTO_SCANNED_extension_is_not_descended_and_NEITHER_is_a_NAMED_one(
        project, tmp_path, monkeypatch):
    """pi descends NEITHER an auto-discovered child NOR a named settings directory.

    ⛔ THE NAME AND THIS LINE USED TO SAY THE OPPOSITE (round 3, P2): the name read
    `…_but_a_NAMED_one_is` and this docstring "pi descends a NAMED settings directory
    and NOT an auto-discovered child", while the BODY asserts both are uncredited
    (`pi_mcp_client_installed(project) is False`). `8b02bac4d168e` removed the descent
    entirely and updated only the body, so `pytest -v` and every failure message
    quoting the test id advertised the behaviour the file exists to forbid.

    ⛔ THE FALSE GREEN THIS CLOSES: `~/.pi/agent/extensions/mcp-client/` holding
    `package.json` (no `pi` block) + `src/index.ts` was credited here, while pi calls
    `resolveExtensionEntries` ONCE on an auto-discovered child and accepts only
    `pi.extensions` / `index.ts` / `index.js`. Measured on the real binary: pi emitted no
    load attempt at all, the verifier wrote and greened `<repo>/.mcp.json`, and
    `pi mcp list` then reported "No MCP servers configured".
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    nested = home / ".pi" / "agent" / "extensions" / "mcp-client"
    (nested / "src").mkdir(parents=True)
    (nested / "package.json").write_text(
        json.dumps({"name": "pi-mcp-client", "main": "src/index.ts"}), encoding="utf-8")
    (nested / "src" / "index.ts").write_text("// entry\n", encoding="utf-8")

    assert mcp_selfcheck._pi_extension_dir_is_loadable(nested) is False
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
        "an auto-discovered child is NOT descended by pi")
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"]

    # …and the SAME tree NAMED by the settings is not credited either: the descent is
    # gone everywhere, because the child-membership rules it would need are exactly the
    # ones that kept being wrong (rounds 14, 16, 20).
    settings = home / ".pi" / "agent" / "settings.json"
    moved = home / ".pi" / "agent" / "vendor" / "mcp-client"
    moved.parent.mkdir(parents=True)
    nested.rename(moved)
    settings.write_text(json.dumps({"extensions": [str(moved)]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False


def test_the_shapes_pi_RESOLVER_drops_are_not_credited(project, tmp_path, monkeypatch):
    """Three more credit-direction shapes found at review round 15.

    ⛔ Each was measured end-to-end as a false green — installer writes, verdict says
    `OK … 26 tools registered`, and pi loads none of it:

    * an IGNORED extension: pi applies `.gitignore`/`.ignore`/`.fdignore` in the
      extensions root, so a checkout that ignores a vendored extension loads none of it;
    * a SUFFIX-LESS auto-scanned file: pi auto-loads only `.ts`/`.js`;
    * a `pi.extensions` MANIFEST that is a bare STRING: `readPiManifest` requires an
      array of strings and otherwise falls through to `index.ts`/`index.js`.

    All three are decided here in the fail-closed direction (not credited), which is a
    visible DOWN, never a green.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    root = home / ".pi" / "agent" / "extensions"

    # (1) ignored child
    ext = root / "mcp-client"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// entry\n", encoding="utf-8")
    (root / ".gitignore").write_text("mcp-client/\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, "ignored by .gitignore"
    (root / ".gitignore").unlink()
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True

    # (2) suffix-less auto-scanned FILE
    (ext / "index.ts").unlink()
    ext.rmdir()
    (root / "mcp-client").write_text("#!/bin/sh\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, "pi loads only .ts/.js"
    (root / "mcp-client").unlink()

    # (3) string-form manifest
    ext.mkdir()
    (ext / "package.json").write_text(
        json.dumps({"pi": {"extensions": "src/entry.ts"}}), encoding="utf-8")
    (ext / "src").mkdir()
    (ext / "src" / "entry.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
        "pi requires an ARRAY of strings for pi.extensions")
    (ext / "package.json").write_text(
        json.dumps({"pi": {"extensions": ["src/entry.ts"]}}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_an_IGNORE_FILE_in_the_extension_root_leaves_the_answer_UNDECIDED(
        project, tmp_path, monkeypatch):
    """`**/mcp-client` excludes it in pi; `fnmatch` says it does not — so we do not decide.

    ⛔ THE FALSE GREEN THIS CLOSES: pi applies the extensions root's ignore files with
    `ignore`-package semantics, where `**/mcp-client`, `**/mcp-client.ts` and
    `**/*client*` all exclude the extension. A hand-rolled `fnmatch` read them as "not
    ignored", credited the loader, and wrote + greened `<repo>/.mcp.json` — while pi's
    resolver enabled only `builtin:mcp`. Same rule the `!` tokens get: an unevaluated
    matcher means UNDECIDED, and undecided is not credited.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    root = home / ".pi" / "agent" / "extensions"
    (root / "mcp-client").mkdir(parents=True)
    (root / "mcp-client" / "index.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True

    for pattern in ("**/mcp-client", "**/mcp-client.ts", "**/*client*"):
        (root / ".gitignore").write_text(pattern + "\n", encoding="utf-8")
        assert mcp_selfcheck.pi_mcp_client_installed(project) is False, pattern
        assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
            "pi-builtin"], pattern

    # Comments and blank lines are not rules.
    (root / ".gitignore").write_text("# nothing here\n\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_a_RELATIVE_settings_entry_is_not_credited(project, tmp_path, monkeypatch):
    """pi resolves a settings entry against ITS baseDir, not this process's cwd."""
    home = _home_without_extension(tmp_path, monkeypatch)
    named = tmp_path / "vendor" / "mcp-client"
    named.mkdir(parents=True)
    (named / "index.ts").write_text("// entry\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = home / ".pi" / "agent" / "settings.json"
    settings.write_text(json.dumps({"extensions": ["vendor/mcp-client"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False, (
        "a relative entry resolves against pi's baseDir, which this module does not model")

    settings.write_text(json.dumps({"extensions": [str(named)]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_a_DOT_SLASH_builtin_token_is_read_the_way_pi_normalises_it(
        project, tmp_path, monkeypatch):
    """`-./builtin:mcp` disables the builtin in pi (`normalizeExactPattern`).

    ⛔ THE FALSE GREEN THIS CLOSES: the strict string compare missed the leading `./`, so
    the builtin was credited, `~/.pi/agent/mcp.json` was written and greened, and pi —
    which normalises the prefix away and disabled the builtin — had NO MCP loader at all.
    An unrecognised spelling that mentions the resource is UNDECIDED, which is not
    credited either.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    settings = home / ".pi" / "agent" / "settings.json"
    for token in ("-./builtin:mcp", "-.\\builtin:mcp"):
        settings.write_text(json.dumps({"extensions": [token]}), encoding="utf-8")
        assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is False, token
        assert mcp_selfcheck.active_loaders("pi", project) == (), token

    # A form we do not model, that still names the resource, is undecided — not credited.
    settings.write_text(
        json.dumps({"extensions": ["-builtin:mcp/v2"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is False

    # An unrelated builtin's token changes nothing.
    settings.write_text(
        json.dumps({"extensions": ["-builtin:codemode"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is True


def test_builtin_PRECEDENCE_is_pis_not_the_list_order(project, tmp_path, monkeypatch):
    """`-` beats `+` as SETS in pi, whatever the array order.

    ⛔ A last-match-wins loop read `["-builtin:mcp", "+builtin:mcp"]` as ENABLED while pi
    disables it (`!` → `+` → `-`, each applied as a set), and the installer then wrote
    and greened `~/.pi/agent/mcp.json` on a box with no MCP loader at all.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    settings = home / ".pi" / "agent" / "settings.json"
    for tokens in (["-builtin:mcp", "+builtin:mcp"],
                   ["+builtin:mcp", "-builtin:mcp"]):
        settings.write_text(json.dumps({"extensions": tokens}), encoding="utf-8")
        assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is False, tokens
        assert mcp_selfcheck.active_loaders("pi", project) == (), tokens

    # Only `+`: enabled, whichever slot it occupies.
    settings.write_text(json.dumps({"extensions": ["+builtin:mcp"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is True


def test_an_UNDECIDED_project_answer_blocks_the_global_credit(
        project, tmp_path, monkeypatch):
    """pi's `projectEnabled ?? global`: a project pattern that matched DECIDES.

    ⛔ Global `+builtin:mcp` plus a trusted project `!**`: pi's project pattern matches
    the resource string and disables the builtin; the model treated the project's
    undecided as "no answer", fell through to the global `+`, credited the builtin, and
    wrote a file nothing reads.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(project.resolve()): True})
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["+builtin:mcp"]}), encoding="utf-8")
    (project / ".pi").mkdir(exist_ok=True)
    (project / ".pi" / "settings.json").write_text(
        json.dumps({"extensions": ["!**"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is False
    assert mcp_selfcheck.active_loaders("pi", project) == ()

    # A project that says NOTHING about it still falls through to the global answer.
    (project / ".pi" / "settings.json").write_text(
        json.dumps({"extensions": ["-skills/legacy"]}), encoding="utf-8")
    assert mcp_selfcheck.pi_builtin_mcp_enabled(project) is True


def test_a_NAMED_file_that_is_not_the_entry_module_is_not_credited(
        project, tmp_path, monkeypatch):
    """`…/mcp-client/README.md` has the name in a component; it is not the extension.

    ⛔ pi adds a configured FILE path verbatim and `jiti.import` of a non-module fails,
    so the extension never runs. Crediting it wrote and greened `<repo>/.mcp.json`
    (measured: pi's own run emitted zero `[mcp-client]` lines while the verifier reported
    `loader: mcp-client`).
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    vendor = home / ".pi" / "agent" / "vendor" / "mcp-client"
    vendor.mkdir(parents=True)
    (vendor / "README.md").write_text("# docs\n", encoding="utf-8")
    (vendor / "helper.ts").write_text("// helper\n", encoding="utf-8")
    (vendor / "index.ts").write_text("// entry\n", encoding="utf-8")
    settings = home / ".pi" / "agent" / "settings.json"

    for name in ("README.md", "helper.ts"):
        settings.write_text(
            json.dumps({"extensions": [str(vendor / name)]}), encoding="utf-8")
        assert mcp_selfcheck.pi_mcp_client_installed(project) is False, name

    # The ENTRY module of that directory IS the extension.
    settings.write_text(
        json.dumps({"extensions": [str(vendor / "index.ts")]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True

    # …and so is the directory itself (its own entry file is loadable).
    settings.write_text(json.dumps({"extensions": [str(vendor)]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_a_named_directory_is_never_credited_through_its_CHILDREN(
        project, tmp_path, monkeypatch):
    """No descent: every child-membership rule pi applies is one we do not reproduce.

    ⛔ THE FALSE GREEN THIS CLOSES (review round 20): a settings-named directory
    `vendor/mcp-client` with no root entry but a loadable child `src/index.ts` whose own
    `.gitignore` excludes `src/`. pi's collector applies the ignore rules and skips the
    child; the descender enumerated every child and credited the loader — writing and
    greening `<repo>/.mcp.json` while pi ran only the built-in.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    named = home / ".pi" / "agent" / "vendor" / "mcp-client"
    (named / "src").mkdir(parents=True)
    (named / "src" / "index.ts").write_text("// entry\n", encoding="utf-8")
    (named / ".gitignore").write_text("src/\n", encoding="utf-8")
    settings = home / ".pi" / "agent" / "settings.json"
    settings.write_text(json.dumps({"extensions": [str(named)]}), encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"]

    # Remove the ignore rule: still not credited, because the descent itself is gone.
    (named / ".gitignore").unlink()
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False

    # The entry at the DIRECTORY's own level is what makes it creditable.
    (named / "index.ts").write_text("// entry\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True


def test_PI_CODING_AGENT_DIR_is_honoured(project, tmp_path, monkeypatch):
    """pi resolves its agent dir through `getAgentDir()`, which reads this env var.

    ⛔ Hardcoding `~/.pi/agent` made the write target, the read target, the loader credit
    and the trust store all resolve to a directory pi may not be using — and because the
    module read its own write back, the verdict stayed non-DOWN while `pi mcp list`
    reported "No MCP servers configured": #14904, one environment variable over.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    agent = tmp_path / "elsewhere" / "pi-agent"
    agent.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    assert mcp_selfcheck._pi_agent_dir() == agent

    # The install writes into THAT directory, not the default.
    result = harness_onboard.write_config("pi", project, scope="auto")
    wrote = " ".join(result.wrote)
    assert str(agent / "mcp.json") in wrote, (
        f"the write must target pi's real agent dir: {result.wrote}")
    assert str(home / ".pi" / "agent" / "mcp.json") not in wrote, (
        f"the default agent dir is not what pi reads here: {result.wrote}")

    # The extension roots and the trust store follow it too.
    (agent / "extensions" / "mcp-client").mkdir(parents=True)
    (agent / "extensions" / "mcp-client" / "index.ts").write_text("// e\n", encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is True
    (agent / "trust.json").write_text(json.dumps({str(project.resolve()): True}),
                                      encoding="utf-8")
    assert mcp_selfcheck.pi_saved_project_trust(project) is True

    # A `~`-rooted value is expanded, as pi expands it.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/elsewhere-agent")
    assert mcp_selfcheck._pi_agent_dir() == home / "elsewhere-agent"


def test_the_EXTENSION_base_layer_stays_HOME_LITERAL_under_the_env_var(
        project, tmp_path, monkeypatch):
    """`mcp-client` reads `<homedir>/.pi/agent/.mcp.json`; only the built-in follows the env.

    ⛔ THE FALSE GREEN THIS CLOSES (review round 22): resolving EVERY `~/.pi/agent/...`
    through `getAgentDir()` made `--scope user` write `<agentDir>/.mcp.json`, which
    mcp-client never reads (its base is home-literal — `grep -c PI_CODING_AGENT_DIR
    index.ts` → 0) and the built-in does not read either. The verdict was `ok` about a
    file no loader opens.
    """
    home = _home_with_extension(tmp_path, monkeypatch)
    agent = tmp_path / "custom-agent"
    # ⛔ INSTALL IT IN THE ENV-NAMED ROOT: with `PI_CODING_AGENT_DIR` set, pi loads user
    # extensions from `<agentDir>/extensions`, so a copy under `~/.pi/agent/extensions`
    # would not be loaded by pi and must not be credited here either.
    (agent / "extensions" / "mcp-client").mkdir(parents=True)
    (agent / "extensions" / "mcp-client" / "index.ts").write_text("// e\n", encoding="utf-8")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))

    # The built-in's layers DO follow the env var…
    assert mcp_selfcheck._resolve_layer("~/.pi/agent/mcp.json") == agent / "mcp.json"
    # …and the extension's does NOT.
    assert mcp_selfcheck._resolve_layer("~/.pi/agent/.mcp.json") == (
        home / ".pi" / "agent" / ".mcp.json")

    result = harness_onboard.write_config("pi", project, scope="user")
    wrote = " ".join(result.wrote)
    assert str(home / ".pi" / "agent" / ".mcp.json") in wrote, (
        f"mcp-client reads the HOME-literal base layer: {result.wrote}")
    assert str(agent / ".mcp.json") not in wrote, (
        f"no loader reads <agentDir>/.mcp.json: {result.wrote}")


def test_the_CAPTURE_seam_follows_the_env_agent_dir(project, tmp_path, monkeypatch):
    """`onboard`'s capture/volunteer extensions land where pi loads extensions from.

    ⛔ The contract hardcoded `.pi/agent/extensions`, so with `PI_CODING_AGENT_DIR` set
    `onboard` reported the seam installed while the env-named agent dir stayed empty and
    pi never loaded it.
    """
    from tortoise import hook_install

    home = _home_without_extension(tmp_path, monkeypatch)
    agent = tmp_path / "custom-agent"
    agent.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    # ⛔ GRADE THE PATH THE INSTALL USES, NOT THE CONSTRUCTOR (review round, P2).
    # `_pi_artifact_contract()` answers the same value at import time, so a test that
    # called only it stayed green while `artifact_root` — what `install_capture`,
    # `detect_artifact_install` and `hooks status` actually read — kept returning the
    # frozen default. The env is set AFTER the import here on purpose: that is the case
    # the derivation has to survive.
    assert hook_install.artifact_root("pi", Path.home()).resolve() == (
        agent / "extensions").resolve(), hook_install.artifact_root("pi", Path.home())

    # UNSET → the default root, unchanged.
    monkeypatch.delenv("PI_CODING_AGENT_DIR")
    assert hook_install.artifact_root("pi", Path.home()) == (
        home / ".pi" / "agent" / "extensions")
    assert hook_install.artifact_home(
        "pi", hook_install.artifact_root("pi", Path.home())) == home, (
        "`--dir` → home must round-trip (#5351) on the default shape")


def test_hooks_status_survives_an_agent_dir_OUTSIDE_home(tmp_path, monkeypatch):
    """`artifact_home` is the inverse of the install root — including an absolute one.

    ⛔ `PI_CODING_AGENT_DIR` may point outside `$HOME`; the contract's relpath is then
    absolute and `parents[len(parts) - 1]` raised IndexError, so `hooks status` crashed on
    the install `onboard` had just written.
    """
    from tortoise import hook_install

    _home_without_extension(tmp_path, monkeypatch)
    outside = tmp_path / "outside-agent"
    outside.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(outside))
    root = outside / "extensions"
    assert hook_install.artifact_home("pi", root) == Path(root.anchor)


def test_an_ABSOLUTE_agent_dir_UNDER_home_is_not_re_anchored(
        tmp_path, monkeypatch):
    """An absolute `PI_CODING_AGENT_DIR` under `$HOME` must not become home-relative.

    ⛔ MEASURED BEFORE THIS GUARD (review round 6, P2): the relpath was
    `resolved.relative_to(Path.home()) / "extensions"` for EVERY resolved dir, so
    `PI_CODING_AGENT_DIR=<home>/custom/agent` produced the RELATIVE
    `custom/agent/extensions`, and `artifact_root("pi", <other home>)` answered
    `<other home>/custom/agent/extensions` — a directory pi never reads — while the SAME
    value outside home stayed absolute and WAS honoured. Two halves of one documented
    rule disagreeing is the #14904 shape: the seam lands where no running loader looks,
    and the callers that supply a `home` (`install_capture(..., home=…)`,
    `session_verify.resolve_install_root`) are exactly the ones that cannot see it.
    """
    from tortoise import hook_install

    home = _home_without_extension(tmp_path, monkeypatch)
    agent = home / "custom" / "agent"
    agent.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))

    assert hook_install._pi_extensions_relpath() == agent / "extensions"
    other = tmp_path / "other-home"
    # pi reads the env dir, period: no caller-supplied home may move the seam.
    assert hook_install.artifact_root("pi", other) == agent / "extensions"
    assert hook_install.artifact_root("pi", home) == agent / "extensions"
    # …and the inverse (#5351 round-trip) agrees with it.
    assert hook_install.artifact_home("pi", agent / "extensions") == Path(agent.anchor)

    # A `~`-rooted value IS home-relative by definition — that must not regress.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/sub/agent")
    assert hook_install._pi_extensions_relpath() == Path("sub/agent/extensions")
    assert hook_install.artifact_root("pi", other) == (
        other / "sub" / "agent" / "extensions")

    # …and so is the unset default.
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    assert hook_install._pi_extensions_relpath() == Path(".pi/agent/extensions")
    assert hook_install.artifact_root("pi", other) == (
        other / ".pi" / "agent" / "extensions")


def test_an_ABSOLUTE_agent_dir_does_NOT_widen_the_symlink_guard_to_the_ROOT(
        tmp_path, monkeypatch):
    """`artifact_home`'s ANCHOR answer is a correct inverse and a useless guard.

    ⛔ MEASURED (review round 9, P2 — against THIS PR's own round-6 fix):
    `artifact_home` inverts an ABSOLUTE contract relpath at the filesystem ANCHOR
    (`/ / /a/b/extensions` is `/a/b/extensions` for any base, so the anchor is the only
    base that inverts it), and the CONSUMERS used that answer as the root the install's
    symlink guard is scoped to. `_symlink_escape("/", x)` can never refuse — every
    absolute `x` has `/` among its parents — so with
    `PI_CODING_AGENT_DIR=<home>/custom/agent` (the shape `tortoise install pi` itself
    recommends) a seam that was a leaf symlink pointing OUTSIDE the install was
    ACCEPTED and the user's link was replaced by a regular file, with no message and no
    backup, where the SAME shape was refused before the env value was honoured
    (`hooks upgrade` printed `Refusing: … resolves to … outside the install home`).

    The `symlinked-install` half: `_symlink_in_path("/", root)` also walks every
    component from the filesystem root, so a `$HOME` reached through a symlink alias was
    reported as a `symlinked-install` on a HEALTHY install, with a remedy ("replace it
    with a real directory") the user cannot carry out.

    MUTATION: delete the `artifact_install_scope` call in `_install_guard` → the
    anchor comes back, `res.ok` becomes True and the link is replaced.
    """
    from tortoise import capture_install, hook_install

    home = _home_without_extension(tmp_path, monkeypatch)
    agent = home / "custom" / "agent"
    ext = agent / "extensions"
    ext.mkdir(parents=True)
    outside = tmp_path / "repo-copy.ts"
    outside.write_text("// the user's own copy\n")
    dst = ext / capture_install.PI_EXTENSION_NAME
    dst.symlink_to(outside)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))

    derived = hook_install.artifact_home("pi", ext)
    # The ANCHOR is the correct INVERSE (pinned by
    # `test_hooks_status_survives_an_agent_dir_OUTSIDE_home`) — it is the CONSUMERS
    # that must not treat it as a home.
    assert derived == Path(agent.anchor)
    assert hook_install.artifact_install_scope("pi", derived) == agent, (
        "a guard scoped to `/` refuses nothing: the scope is the SEAM's own dir")

    # …and the symlink scan below the scope does not walk the user's home alias.
    assert hook_install._symlink_in_path(agent, ext) is None

    # The REAL caller shape: `hooks upgrade` hands the DERIVED home to the installer.
    res = capture_install.install_capture("pi", root=ext, home=derived)
    assert not res.ok, (
        "the installer accepted a seam symlinked OUTSIDE the install once the guard "
        "was scoped to the filesystem root")
    assert "outside" in res.error.lower(), res.error
    assert dst.is_symlink(), "the installer wrote THROUGH the user's symlink"
    assert outside.read_text() == "// the user's own copy\n", (
        "the symlink TARGET was overwritten")


def test_an_AGENT_DIR_SHAPE_we_cannot_reproduce_credits_NO_loader(
        project, tmp_path, monkeypatch):
    """`~user` and a relative value are shapes pi anchors at ITS cwd, not ours.

    ⛔ MEASURED: `PI_CODING_AGENT_DIR='~weird'` made the installer write
    `$HOME/weird/...` (string substitution) while pi resolves `<cwd>/~weird` (it expands
    ONLY `~` and `~/…`), so `onboard` printed `OK … 26 tools registered`, exit 0, and
    `pi mcp list` reported "No MCP servers configured". A relative value anchors the seam
    at `$HOME` while pi anchors it at the cwd. Neither is reproduced, so neither is
    credited.

    ⛔ `file://` USED TO BE ASSERTED HERE AND IS NOT A MEMBER OF THIS CLASS (round 28,
    P2): pi converts it through `fileURLToPath` to an ABSOLUTE path, so no cwd is
    involved. It is asserted as CREDITED, with its own test below, and this test now
    pins the refusal on the two shapes whose meaning really does depend on where pi was
    started.
    """
    _home_without_extension(tmp_path, monkeypatch)
    for value in ("~weird", "relagent"):
        monkeypatch.setenv("PI_CODING_AGENT_DIR", value)
        assert mcp_selfcheck._pi_agent_dir_is_known() is False, value
        assert mcp_selfcheck.active_loaders("pi", project) == (), value
        assert harness_onboard.write_config("pi", project, scope="auto").wrote == [], (
            f"`{value}` is not a shape we resolve, so nothing may be written")

    # The shapes we DO reproduce all remain creditable.
    for value in ("", "~", "~/sub", "~//sub", str(tmp_path / "abs-agent")):
        if value:
            monkeypatch.setenv("PI_CODING_AGENT_DIR", value)
        else:
            monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
        assert mcp_selfcheck._pi_agent_dir_is_known() is True, value
        assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
            "pi-builtin"], value

    # ⛔ `~//x` CONCATENATES in pi (`join(home, "//x")` → `<home>/x`); a naive
    # `home / "/x"` discards the home and writes to `/x`, which pi never reads.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~//sub")
    assert mcp_selfcheck._pi_agent_dir() == Path.home() / "sub"


def test_a_FILE_URL_agent_dir_IS_reproduced_because_pi_resolves_it_exactly(
        project, tmp_path, monkeypatch):
    r"""`file://` is an ABSOLUTE agent dir in pi, so refusing it was a false DOWN.

    ⛔ THE MEASURED FALSE DOWN (round 28, P2 — a REOPEN of round 24, argued in the code
    comment where that decision lives). pi's `normalizePath` ends with
    `/^file:\/\//.test(value) ? fileURLToPath(value) : value`, i.e. `file://` is converted
    to a real absolute directory with no cwd involved — measured on pi's own
    `dist/config.js::getAgentDir`: `file:///tmp/x` → `/tmp/x` and its built-in file →
    `/tmp/x/mcp.json`. This module nonetheless refused the shape (round 24 had measured a
    write no loader read, but that write went to `<cwd>/file:/tmp/x/…` because
    `Path('file:///tmp/x')` collapses `//`), so the verdict printed `no-loader`/
    `loader-ignores-file` DOWN for an installed, enabled loader and `onboard` refused with a
    remedy the box already satisfied.
    """
    from tortoise import capture_install

    _home_without_extension(tmp_path, monkeypatch)
    agent = tmp_path / "url-agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", f"file://{agent}")

    assert mcp_selfcheck._pi_agent_dir_is_known() is True
    assert mcp_selfcheck._pi_agent_dir() == agent
    assert mcp_selfcheck.pi_agent_dir_unresolvable() is None
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "pi-builtin"], "a `file://` agent dir must credit the loader pi reads"

    # The write follows the URL, not `$HOME` and not the process cwd.
    out = harness_onboard.write_config("pi", project, scope="auto")
    assert out.wrote == [str(agent / "mcp.json")], out.wrote
    assert not out.refusals, out.refusals
    assert (agent / "mcp.json").exists(), "nothing was written where pi looks"

    # …and the CAPTURE half follows the same declaration (its own guard asks the same
    # predicate), so the seam cannot stay behind on the MCP half's fix.
    seam = capture_install.install_capture(
        "pi", root=project, dry_run=False, introduce_read_seam=False)
    assert seam.ok and not seam.error, seam.error
    assert (agent / "extensions" / "tortoise-capture.ts").exists(), (
        "the capture seam did not land in the agent dir pi reads")
    assert not (tmp_path / "home-plain" / ".pi" / "agent" / "extensions").exists()

    # `fileURLToPath` SHAPES, pinned so the fix cannot be read as "any `file:` string".
    # Each row was MEASURED against pi's own `getAgentDir` (round 29, reviewer findings
    # 1/2/3 — three of the four refusals are pi RAISING, and a lenient reading here writes
    # the config into a directory pi cannot even construct):
    #   trailing slash        → `/tmp/x` in pi      → same dir here
    #   `%20`                 → decoded by both
    #   `LocalHost`           → WHATWG LOWERCASES the host, so pi answers `/tmp/x` here too
    #                           (a case-sensitive compare refused it — a false DOWN)
    #   `file://` (empty path) → `/` in pi, `/mcp.json` its file — matching beats guessing
    #   `%2f`                 → pi THROWS (TypeError: must not include encoded /)
    #   `%zz`, `%FF`          → pi THROWS (URIError: URI malformed)
    #   `file:` without `//`  → pi keeps it a RELATIVE literal
    #   a non-`localhost` host→ pi THROWS
    monkeypatch.setenv("PI_CODING_AGENT_DIR", f"file://{agent}/")
    assert mcp_selfcheck._pi_agent_dir() == agent
    spaced = tmp_path / "a b"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", f"file://{tmp_path}/a%20b")
    assert mcp_selfcheck._pi_agent_dir() == spaced, "a percent-escape must be decoded"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", f"file://LocalHost{agent}")
    assert mcp_selfcheck._pi_agent_dir() == agent, (
        "WHATWG lowercases the host, so `LocalHost` is `localhost` in pi")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "file://")
    assert mcp_selfcheck._pi_agent_dir_is_known() is True
    assert mcp_selfcheck._pi_agent_dir() == Path("/"), "pi answers `/` for an empty path"
    for unknown in (f"file:{agent}", "file://elsewhere/share", "file:",
                    f"file://{agent}/%2f", f"file://{agent}/a%2fb",
                    f"file://{agent}/x%zz", f"file://{agent}/%FF"):
        monkeypatch.setenv("PI_CODING_AGENT_DIR", unknown)
        assert mcp_selfcheck._pi_agent_dir_is_known() is False, unknown
        assert mcp_selfcheck.pi_agent_dir_unresolvable() is not None, unknown

    # ⛔ AND THE REFUSAL MUST NOT NAME A CAUSE THAT IS NOT THIS ONE (round 29, P2): a
    # refused `file:` value is not "anchored at pi's cwd" — pi RAISES on it — and the old
    # remedy ("set it to … a `file://` URL") prescribed what the user had already done.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "file://elsewhere/share")
    sentence = mcp_selfcheck.pi_agent_dir_unresolvable()
    assert "fileURLToPath" in sentence and "localhost" in sentence, sentence
    assert "cwd" not in sentence, sentence


def test_a_TILDE_value_with_DOTDOT_is_collapsed_LEXICALLY_like_pi(
        project, tmp_path, monkeypatch):
    """pi's `join` collapses `..` textually; the kernel would follow a symlink first.

    ⛔ THE FALSE GREEN THIS CLOSES: `PI_CODING_AGENT_DIR='~/link/../agent2'` with
    `link -> real/sub/data` wrote `<home>/real/sub/agent2/mcp.json` (the kernel resolved
    the symlink BEFORE the `..`), while pi's lexical `join` reads
    `<home>/agent2/mcp.json` — and `onboard` reported `OK … 26 tools registered`, exit 0.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / "real" / "sub" / "data").mkdir(parents=True)
    (home / "link").symlink_to(home / "real" / "sub" / "data", target_is_directory=True)

    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/link/../agent2")
    assert mcp_selfcheck._pi_agent_dir() == home / "agent2", (
        "the `..` must be collapsed before the filesystem sees it")

    # `~/./x` and `~/x/../y` likewise.
    for value, expected in (("~/./x", home / "x"), ("~/x/../y", home / "y")):
        monkeypatch.setenv("PI_CODING_AGENT_DIR", value)
        assert mcp_selfcheck._pi_agent_dir() == expected, value


def test_the_TRUST_note_survives_a_SUBDIRECTORY_install(project, tmp_path,
                                                        monkeypatch):
    """The trust warning must follow the loader's OWN walk, not the tiered one's.

    ⛔ `_config_path` writes with `walkup=primary.walkup_project is not False`, which
    is **False** for pi's built-in (`<cwd>/<rel>` and nothing else). `_layer_path`
    left that default at True, so from `<repo>/sub` it answered `<repo>/.pi/mcp.json`
    while the write landed at `<repo>/sub/.pi/mcp.json` — the `==` never matched, and
    the ONE message that says a trust-gated write may be ignored was silently dropped
    in exactly the configuration the built-in's no-walk-up rule makes likely.
    """
    _home_without_extension(tmp_path, monkeypatch)
    sub = project / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    result = harness_onboard.write_config("pi", sub, scope="project")
    assert str(sub / ".pi" / "mcp.json") in result.wrote, (
        result.wrote + result.actions + result.refusals)
    assert not (project / ".pi" / "mcp.json").exists(), (
        "the built-in joins the CWD; it must not walk up to the repo root")
    assert "TRUST" in " ".join(result.actions), (
        f"the trust-gated write must SAY so from a subdirectory: {result.actions}")


def test_a_SECOND_active_loader_declaring_the_same_server_is_REPORTED(
        project, tmp_path, monkeypatch):
    """Installing the extension later leaves a live duplicate — it must be NAMED.

    ⛔ Both loaders then read a `tortoise` entry, so the agent gets two connections and
    a duplicate `mcp__tortoise__*` tool surface, while the install reported only the
    new file (`refusals: []`, actions naming one loader). The entry is NOT removed —
    that loader may be the one another pi process runs — but silence is what lets the
    duplicate go unnoticed.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    first = harness_onboard.write_config("pi", project)
    builtin_layer = home / ".pi" / "agent" / "mcp.json"
    assert str(builtin_layer) in first.wrote, first.wrote
    assert not any("ALSO DECLARED" in a for a in first.actions), first.actions

    ext = home / ".pi" / "agent" / "extensions" / "mcp-client"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "index.ts").write_text("// installed\n", encoding="utf-8")

    second = harness_onboard.write_config("pi", project)
    declared = " ".join(a for a in second.actions if "ALSO DECLARED" in a)
    assert declared, second.actions + second.refusals
    assert str(builtin_layer) in declared, declared
    assert "pi-builtin" in declared, declared
    assert builtin_layer.exists(), (
        "reporting is not deleting: the other loader's declaration is the user's")

    # ⛔ THE ADVICE MUST MATCH WHAT THE RUN DID (round 3, P2). Appended at the top of
    # `write_config`, the message said "the loader written below" on `--dry-run` (where
    # nothing is written) and on a REFUSED write (where the write did not happen) —
    # telling a user to delete the only live entry on the box in favour of a write that
    # never occurred.
    # An idempotent re-run writes NOTHING, so "written below" would be false.
    tidem = " ".join(a for a in harness_onboard.write_config(
        "pi", project, dry_run=True).actions if "ALSO DECLARED" in a)
    assert tidem and "written below" not in tidem, tidem
    # A dry run with a real delta likewise promises nothing.
    (project / ".mcp.json").unlink()
    dry = " ".join(a for a in harness_onboard.write_config(
        "pi", project, dry_run=True).actions if "ALSO DECLARED" in a)
    assert dry and "nothing was written" in dry and "written below" not in dry, dry
    assert not (project / ".mcp.json").exists(), "a dry run must not write"
    (project / ".mcp.json").write_text("{not json", encoding="utf-8")
    refused = harness_onboard.write_config("pi", project)
    assert refused.refusals, "fixture precondition: the write must be refused"
    assert not any("ALSO DECLARED" in a for a in refused.actions), (
        f"a refused write must not advise deleting anything: {refused.actions}")
    (project / ".mcp.json").unlink()


def test_an_entry_the_other_loader_would_NOT_connect_is_not_a_duplicate(
        project, tmp_path, monkeypatch):
    """Two NEGATIVE gates: what the OTHER loader declares is not what it CONNECTS.

    ⛔ ROUND 2's FIX, PINNED (round 3, P2). The first cut of
    `_other_active_declaration` read the raw file, so it warned "the agent gets TWO
    connections" beside a verdict saying otherwise — an `enabled: false` entry (the
    module's own class is `entry-disabled`) and a trust-gated PROJECT layer pi has not
    been trusted for (`entry-absent`). Both also prescribed deleting a committed,
    correct `.pi/mcp.json`. Nothing in the suite asserted either gate, so the next
    edit could re-open the false positive silently.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    harness_onboard.write_config("pi", project)
    builtin_layer = home / ".pi" / "agent" / "mcp.json"
    ext = home / ".pi" / "agent" / "extensions" / "mcp-client"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "index.ts").write_text("// installed\n", encoding="utf-8")

    # (a) a retained but TURNED OFF entry connects nothing.
    data = json.loads(builtin_layer.read_text(encoding="utf-8"))
    data["mcpServers"]["tortoise"]["enabled"] = False
    builtin_layer.write_text(json.dumps(data), encoding="utf-8")
    assert mcp_selfcheck.check("pi", project_dir=project, live=False).status == (
        mcp_selfcheck.ENTRY_DISABLED), "fixture precondition: pi connects nothing here"
    off = harness_onboard.write_config("pi", project)
    assert not any("ALSO DECLARED" in a for a in off.actions), (
        f"`enabled: false` is NOT a second connection: {off.actions}")

    # (b) a trust-gated PROJECT layer pi has not been trusted for is not read.
    # ⛔ WRITE THE BUILT-IN'S PROJECT LAYER DIRECTLY. `write_config(scope="project")`
    # would target the `mcp-client` loader now that the extension is installed, so the
    # fixture must not go through it — a test that did would grade an empty subject and
    # pass for the wrong reason.
    builtin_layer.unlink()
    (project / ".pi").mkdir(parents=True, exist_ok=True)
    builtin_project = project / ".pi" / "mcp.json"
    builtin_project.write_text(json.dumps({"mcpServers": {"tortoise": {
        "command": "tortoise", "args": ["mcp"],
        "exposure": "direct", "timeout": 60}}}), encoding="utf-8")
    trust = home / ".pi" / "agent" / "trust.json"
    trust.write_text(json.dumps({str(Path(project).resolve()): False}),
                     encoding="utf-8")
    den = harness_onboard.write_config("pi", project)
    assert not any("ALSO DECLARED" in a for a in den.actions), (
        f"a DENIED project layer is not a second connection: {den.actions}")

    # (c) …and the SAME layer, once trusted, IS one — or the gate above would be a
    # blanket silence rather than a read of the trust decision.
    trust.write_text(json.dumps({str(Path(project).resolve()): True}),
                     encoding="utf-8")
    assert mcp_selfcheck.pi_project_trust(Path(project)) is True, (
        "fixture precondition: the trust store must read as PROVEN")
    trusted = harness_onboard.write_config("pi", project)
    assert any("ALSO DECLARED" in a for a in trusted.actions), (
        f"a TRUSTED project layer IS a live second declaration: {trusted.actions}")


def test_the_CAPTURE_seam_REFUSES_an_agent_dir_pi_resolves_differently(
        project, tmp_path, monkeypatch):
    """The capture half must not green the shapes the MCP half refuses.

    ⛔ Measured with `PI_CODING_AGENT_DIR='~weird'`: `write_config` refused correctly
    ("no MCP loader could be CREDITED on this box") while `install_capture("pi")` reported
    `changed=True` and wrote both extensions into the DEFAULT agent dir — a seam pi
    never loads, reported as installed, beside a correct refusal.
    """
    from tortoise import capture_install

    home = _home_without_extension(tmp_path, monkeypatch)
    # ⛔ `file://` IS NOT IN THIS LIST (round 28, P2): pi resolves it through
    # `fileURLToPath`, so it is a credentialed shape and is covered by its own test.
    for value in ("~weird", "relative/dir"):
        monkeypatch.setenv("PI_CODING_AGENT_DIR", value)
        result = capture_install.install_capture(
            "pi", root=project, dry_run=True, introduce_read_seam=False)
        assert not result.ok and result.error, (value, result)
        assert "NOTHING was written" in result.error, result.error
        assert not (home / ".pi" / "agent" / "extensions").exists(), (
            f"{value}: nothing may be written where pi does not look")

    # ⛔ AND THE TWO HALVES MUST NOT CONTRADICT EACH OTHER (round 29, P2): for a `file:`
    # value pi RAISES on, this half used to say "a shape pi resolves by its own rules"
    # while the MCP half said "getAgentDir() raises" in the SAME `onboard` run. One
    # declaration supplies the cause to both now, so the sentences agree by construction.
    for value in ("file://elsewhere/share", f"file://{tmp_path}/%2f"):
        monkeypatch.setenv("PI_CODING_AGENT_DIR", value)
        result = capture_install.install_capture(
            "pi", root=project, dry_run=True, introduce_read_seam=False)
        assert not result.ok and result.error, (value, result)
        assert "`getAgentDir()` raises" in result.error, result.error
        assert "resolves by its own rules" not in result.error, result.error
        assert "NOTHING was written" in result.error, result.error

    # The shapes this module DOES reproduce still install.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/agentdir")
    ok = capture_install.install_capture(
        "pi", root=project, dry_run=True, introduce_read_seam=False)
    assert ok.ok and not ok.error, ok.error

    # ⛔ A SUPPLIED `home` DOES NOT BYPASS IT (round 3, P1). Round 2 scoped the guard
    # to `home is None`, reading a caller-supplied home as "the caller knows where pi
    # looks". It is not: `hooks upgrade`'s NO-`--dir` path passes
    # `artifact_home(root)`, which for these shapes IS `Path.home()`, so the scoped
    # guard was skipped on the env-derived default target and `hooks upgrade` printed
    # `✅ pi capture seam upgraded` over a directory pi never loads. Measured on the
    # real CLI when that scoping was in place — the whole point of this arm is that
    # it cannot come back.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~weird")
    via_home = capture_install.install_capture(
        "pi", root=project, home=home, dry_run=True, introduce_read_seam=False)
    assert not via_home.ok and via_home.error, (
        f"a supplied home must not bypass the refusal: {via_home.error!r}")
    assert "`--dir` does not help" in via_home.error, (
        f"the refusal must say why the caller's explicit target does not repair "
        f"this: {via_home.error}")

    # …and a CREDITED shape with a supplied home installs where the env points.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "abs-agent"))
    explicit = capture_install.install_capture(
        "pi", root=project, home=home, dry_run=False, introduce_read_seam=False)
    assert explicit.ok and not explicit.error, explicit.error
    assert (tmp_path / "abs-agent" / "extensions" / "tortoise-capture.ts").exists()


def test_every_mcp_OAUTH_rule_pi_rejects_is_a_DOWN_the_verifier_sees(
        project, tmp_path, monkeypatch):
    """`oauth` is validated by pi and was NOT modelled, so a typo greened the install.

    ⛔ THE MEASURED FALSE PASS (round 4, P1): with
    `{"url": …, "oauth": {"callbackPort": "8080"}}` in `~/.pi/agent/mcp.json`,
    `_entry_validation_error` answered `None` and `check(live=False)` answered
    `resolves-unprobed` ("carries a credential"), which the `--live` default — the one
    `mcp-status` uses — upgraded to `OK … tools registered`. pi refuses that entry
    (`oauth.callbackPort must be a port number`, `dist/core/mcp-servers.js`) and never
    calls `servers.set`, so the agent had no tools at all. #14904's class, one pi rule
    over.

    Every value below is a rule `validateOAuth` enforces; the LEGAL ones beside them are
    what stops this arm from becoming a false block on a working OAuth config.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    base = {"url": "https://api.example.test/mcp/",
            "headers": {"Authorization": "Bearer tok_14607"}}

    rejected = [
        {"oauth": "yes"},
        {"oauth": {"clientId": 7}},
        {"oauth": {"clientSecret": 7}},
        {"oauth": {"scope": 7}},
        {"oauth": {"clientName": "   "}},
        {"oauth": {"callbackPort": "8080"}},
        {"oauth": {"callbackPort": 0}},
        {"oauth": {"callbackPort": 70000}},
        {"oauth": {"callbackUrl": "https://example.test/cb"}},
        {"oauth": {"callbackUrl": "http://localhost:8080/cb?x=1"}},
        {"oauth": {"callbackUrl": "http://localhost:8080/cb#frag"}},
        {"oauth": {"callbackUrl": "http://localhost:9000/cb", "callbackPort": 8080}},
        {"oauth": {"clientRegistration": "x"}},
        {"oauth": {"clientRegistration": "cimd", "clientId": "abc"}},
        {"oauth": {"clientRegistration": "cimd", "clientName": "abc"}},
        {"oauth": {"clientRegistration": "cimd",
                   "callbackUrl": "http://localhost:8080/other"}},
        {"oauth": {"authServerMetadataUrl": "http://example.test/m"}},
        {"oauth": {"authServerMetadataUrl": "not-a-url"}},
        {"oauth": {"authServerMetadataUrl": "https://example.test:abc/m"}},
        # ⛔ THE LETTER `O` FOR ZERO USED TO CRASH, not grade (round 5, P1):
        # `urlsplit(...).port` raises ValueError and neither `mcp-status` nor
        # `onboard` wraps `check` in a boundary, so the run died with a traceback
        # instead of reporting `entry-invalid`.
        {"oauth": {"callbackUrl": "http://localhost:8O08/callback"}},
        # ⛔ A NUMERIC HOST THAT IS NOT A VALID IPv4 IS A URL `new URL()` THROWS ON
        # (round 6, P2) — the mirror graded both VALID, a false PASS.
        {"url": "http://999.1.1.1/mcp"},
        {"url": "http://1.2.3.4.5/mcp"},
        # ⛔ ROUND 7's classes, each measured against pi's real validator.
        {"url": "http://[fe80::1%25eth0]/mcp"},      # a zone id — WHATWG forbids it,
        #                                              and Python's IPv6Address ACCEPTS
        #                                              it, so the try/except never fired
        {"url": "http://0198/mcp"},                  # octal-by-leading-zero, `9` invalid
        {"url": "http://08/mcp"},
        {"url": "http://ex%20ample.test/mcp"},       # percent-decoded forbidden chars
        {"url": "http://ex%2ftest/mcp"},
        {"url": "http://ex%25/mcp"},
        {"url": "http://2_%af3aa/mcp"},              # invalid UTF-8 in a percent escape
        {"url": "https://%86._/mcp"},
        {"url": "http://ex\x00ample/mcp"},           # raw C0
        {"url": "http://ex\x7fample/mcp"},           # DEL
        {"url": "http://[v1.abc]/mcp"},              # IPvFuture
        # ⛔ ROUND 8: the BRACKET test is about the HOST, not the authority — with
        # userinfo in front of a bracketed host the bracketed grammar was skipped
        # entirely, so a non-IPv6 bracket graded VALID.
        {"url": "http://u@[v1.abc]/mcp"},
        # …and a trailing dot is STRIPPED for the number test, not an exemption from
        # it: every shape round 6 closed is accepted again once a dot is appended.
        {"url": "https://999.1.1.1./mcp"},
        {"url": "https://0198./mcp"},
        {"url": "https://1.2.3.4.5./mcp"},
        {"url": "https://abc.1./mcp"},
        {"url": "https://a.09/mcp"},
        # …and the `null` shapes, on the branch where `oauth` is validated at all.
        {"oauth": None},
        {"oauth": {"callbackPort": None}},
        {"oauth": {"callbackUrl": None}},
        {"oauth": {"clientRegistration": None}},
        {"oauth": {"authServerMetadataUrl": None}},
        # ⛔ `:0` IS A TRUTHY PORT TO pi (its `urlPort` is the STRING `"0"`), so the
        # callbackUrl/callbackPort comparison RUNS even though Python's `0` is falsy —
        # and a `--live` run then answered the real endpoint and printed `OK` for an
        # entry pi never registered.
        {"oauth": {"callbackUrl": "http://localhost:0/callback",
                   "callbackPort": 8080}},
        {"oauth": {"callbackUrl": "http://localhost:0/callback",
                   "callbackPort": 80}},
        # ⛔ EVERY IPv6 SPELLING OF `::1` MATCHES pi's `cimd` rejection; a raw
        # `urlsplit` only caught the canonical one, so these ESCAPED it.
        {"oauth": {"clientRegistration": "cimd",
                   "callbackUrl": "http://[0:0:0:0:0:0:0:1]/callback"}},
        {"oauth": {"clientRegistration": "cimd",
                   "callbackUrl": "http://[::0001]/callback"}},
        {"oauth": {"clientRegistration": "cimd",
                   "callbackUrl": "http://[0::1]/callback"}},
    ]
    for extra in rejected:
        entry = {**base, **extra}
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status == mcp_selfcheck.ENTRY_INVALID, (
            f"pi drops the entry on {extra!r} — got {verdict.line()}")
        assert verdict.exit_code == 1 and not verdict.ok

    legal = [
        {},
        {"oauth": {"callbackPort": 8080, "clientId": "abc", "scope": "read"}},
        {"oauth": {"callbackUrl": "http://127.0.0.1:9000/callback"}},
        {"oauth": {"clientRegistration": "dcr"}},
        {"oauth": {"clientRegistration": "cimd",
                   "callbackUrl": "http://localhost:8080/callback"}},
        {"oauth": {"authServerMetadataUrl": "https://example.test/m"}},
        {"oauth": {"authServerMetadataUrl": "http://localhost/m"}},
    ]
    # ⛔ …AND EVERY URL SPELLING pi ACCEPTS BUT A PREFIX TEST DOES NOT (round 5, P1).
    # `new URL()` normalises these; rejecting them was a false DOWN on a config pi
    # connects — the module's own stated worse error.
    legal += [
        {"url": "HTTPS://example.test/mcp"},
        {"url": "https:example.test/mcp"},
        {"url": "https:/example.test/mcp"},
        {"url": "http://[::1]/mcp", "auth": {"provider": "p"}},
        {"url": "http://[::1]:8000/mcp", "auth": {"provider": "p"}},
        {"url": "http://LOCALHOST:8000/mcp", "auth": {"provider": "p"}},
        {"url": "http://u:p@localhost:8000/mcp", "auth": {"provider": "p"}},
        # ⛔ WHATWG CANONICALISATION (round 6, P2): `new URL` rewrites the numeric
        # shorthands to `127.0.0.1`, compresses IPv6 to `::1`, suppresses the scheme's
        # default port, and treats `\\` as a path separator. Comparing the RAW
        # `urlsplit` values graded every one of these `entry-invalid` — false DOWNs on
        # configs pi connects.
        {"url": "http://127.1/mcp", "auth": {"provider": "p"}},
        {"url": "http://0x7f.0.0.1/mcp", "auth": {"provider": "p"}},
        {"url": "http://0177.0.0.1/mcp", "auth": {"provider": "p"}},
        {"url": "http://2130706433/mcp", "auth": {"provider": "p"}},
        {"url": "http://[0:0:0:0:0:0:0:1]:8000/mcp", "auth": {"provider": "p"}},
        {"url": "http://localhost:80/mcp", "auth": {"provider": "p"}},
        {"url": "https://example.test:8080\\mcp"},
        {"url": "https://example.test/mcp",
         "oauth": {"callbackUrl": "http://localhost:80/callback",
                   "callbackPort": 8080}},
        {"url": "https://example.test/mcp", "oauth": {"callbackPort": 8080.0}},
        # ⛔ ROUND 7: a trailing dot is an ordinary FQDN, a signed label is a DOMAIN
        # (`new URL("https://-4")` accepts, `0198` throws), and a bracket in the
        # USERINFO is percent-encoded rather than refused.
        {"url": "HTTPS://."},
        {"url": "http://P-b9@."},
        {"url": "http://77.\\T"},
        {"url": "https://0bA"},
        {"url": "https://0P"},
        {"url": "https://-4"},
        {"url": "https://0x"},
        {"url": "https://]7AH@.T"},
        {"url": "https:// f%d@cf7"},
        # ⛔ ROUND 8: USERINFO IN FRONT OF AN IPv6 LITERAL. `netloc` is `u:p@[::1]`,
        # which does not start with `[`, so the bracketed grammar was skipped and the
        # URL graded `entry-invalid` — a false block on a config pi connects. And a
        # trailing-dot loopback is CANONICALISED by `new URL` (`127.0.0.1.` →
        # `127.0.0.1`), so `auth` on it is allowed.
        {"url": "http://user:pass@[::1]/mcp"},
        {"url": "http://u:p@[::1]:8000/mcp"},
        {"url": "https://u@[0:0:0:0:0:0:0:1]/mcp"},
        {"url": "http://127.0.0.1./mcp", "auth": {"provider": "p"}},
        {"url": "https://127.1./mcp", "auth": {"provider": "p"}},
        # ⛔ A TRAILING SPACE IS STRIPPED BY WHATWG's PRE-PARSE TRIM.
        {"url": "https://api.example.test "},
    ]
    for extra in legal:
        entry = {**base, **extra}
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status != mcp_selfcheck.ENTRY_INVALID, (
            f"pi ACCEPTS {extra!r} — this is a false block: {verdict.line()}")


def test_the_no_loader_DOWN_names_the_AGENT_DIR_when_that_is_the_cause(
        project, tmp_path, monkeypatch):
    """One cause must not print two contradicting diagnoses in one run.

    ⛔ MEASURED before this fix: an un-creditable `PI_CODING_AGENT_DIR` empties
    `active_loaders`, so `_classify` answered `no-loader` with the remedy "enable pi's
    MCP support … install the `mcp-client` extension" — a remedy the user had already
    satisfied, on a box where the built-in IS enabled (`active_loaders` returns
    `["pi-builtin"]` the moment the variable is unset). The capture half printed the
    true cause in the same run, and `tortoise mcp-status` alone printed only the wrong
    one, so the DOWN had no in-band path to its own cause.
    """
    _home_without_extension(tmp_path, monkeypatch)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~weird")

    verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert verdict.status == mcp_selfcheck.NO_LOADER, verdict.line()
    assert "PI_CODING_AGENT_DIR" in verdict.detail, verdict.detail
    assert "~weird" in verdict.detail, verdict.detail
    assert "install the `mcp-client`" not in verdict.fix, (
        f"the remedy must address the REAL cause, not a loader that is already "
        f"enabled: {verdict.fix}")
    assert "absolute path" in verdict.fix, verdict.fix

    # …and `onboard` refuses with the SAME cause, not the loader sentence.
    refusal = harness_onboard.write_config("pi", project).refusals
    assert refusal and "PI_CODING_AGENT_DIR" in refusal[0], refusal
    assert "no MCP loader could be CREDITED" not in refusal[0], refusal

    # The genuinely-all-disabled case keeps its own wording.
    monkeypatch.delenv("PI_CODING_AGENT_DIR")
    settings = tmp_path / "home-plain" / ".pi" / "agent" / "settings.json"
    settings.write_text(json.dumps({"extensions": ["-builtin:mcp"]}),
                        encoding="utf-8")
    disabled = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert disabled.status == mcp_selfcheck.NO_LOADER, disabled.line()
    assert "no MCP loader could be CREDITED" in disabled.detail, disabled.detail
    # ⛔ AND THE REMEDY NAMES BOTH CAUSES (round 29, P2). It used to assert only "a token
    # that steps out of its base directory", so a box disabled by a plain `-builtin:mcp`
    # was sent to hunt a token that steps nowhere — and the sentence had lost its verb
    # ("for a token that steps out of its base directory cannot be evaluated").
    assert "-builtin:mcp" in disabled.fix, disabled.fix
    assert "!../**" in disabled.fix, disabled.fix
    assert "cannot evaluate" in disabled.fix, disabled.fix


def test_a_UNICODE_DIGIT_host_is_GRADED_not_a_traceback(project, tmp_path,
                                                        monkeypatch):
    """`str.isdigit()` is not WHATWG's digit test, and `int()` refuses what it admits.

    ⛔ MEASURED (round 9, P1): `str.isdigit()` is True for U+00B2, U+2460, U+2488 …
    while `int()` raises on them, so `https://①/mcp` in `<agentDir>/mcp.json` made
    `_ipv4_label` raise and took `classify` AND `check` — hence `tortoise mcp-status`
    and `tortoise onboard --harness pi` — down with a ValueError TRACEBACK, while pi
    ACCEPTS that host. Neither command wraps `check` in a boundary, so the module's
    "a VERDICT, never a traceback" promise was broken by a host nobody would call
    exotic.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    for host in ("\u2460", "\u00b2", "\u2488", "a\u2461b"):
        entry = {"url": f"https://{host}/mcp",
                 "headers": {"Authorization": "Bearer t"}}
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        # The assertion is that this RETURNS. A raise fails the test with the traceback.
        mcp_selfcheck.check("pi", project_dir=project, live=False)
        mcp_selfcheck.classify("pi", project_dir=project)


def test_a_BENIGN_extension_exclusion_does_not_disable_the_BUILTIN(
        project, tmp_path, monkeypatch):
    """A `!` glob that cannot name `builtin:mcp` must not answer for it.

    ⛔ MEASURED (round 9, P1): ANY non-empty `!` token decided DISABLED, so
    `{"extensions": ["!**/*.test.ts"]}` — which pi's own minimatch does NOT match
    against `builtin:mcp` — reported the built-in loader OFF. On a plain box that
    emptied `active_loaders`, `classify` answered `no-loader`, and
    `tortoise onboard --harness pi` REFUSED itself with a remedy the user had already
    satisfied ("keep the built-in MCP support enabled"), writing nothing.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    settings = home / ".pi" / "agent" / "settings.json"

    # Patterns that cannot name the builtin contribute NO answer — INCLUDING a padded one,
    # which pi COLLECTS as an override (its RAW first character is the prefix) but whose
    # untrimmed subject matches nothing (round 11, P2; wording corrected after a review
    # finding: a stripped copy made the padded spelling a disable, and `onboard` refused an
    # install pi would load).
    #
    # ⛔ THE CWD IS PINNED, AND THAT IS NOT COSMETIC (round 22, P2). The GLOBAL list's
    # builtin subject is `<cwd>/builtin:<name>` RELATIVE TO THE AGENT DIR, so
    # `!extensions/**` really does disable the builtin when the session starts inside
    # `<agentDir>/extensions` — the sibling test
    # `test_a_GLOBAL_exclusion_matching_the_cwd_relative_subject_disables_the_builtin`
    # pins that half. This loop asserts the OTHER half (a pattern that cannot match from
    # THIS cwd decides nothing), so the cwd is set explicitly instead of inherited from
    # the launcher: unpinned, the same assertion flipped depending on where pytest was
    # started, which is the shape this suite exists to make impossible.
    monkeypatch.chdir(tmp_path)
    for benign in (["!**/*.test.ts"], ["!extensions/**"], ["!old-*"],
                   ["!builtin:mcp "], [" -builtin:mcp"], ["!builtin: mc"],
                   ["!builtin:{mcp}"], ["/builtin:mcp"],
                   ["!./builtin:mcp"], ["!builtin:mcp/."]):
        settings.write_text(json.dumps({"extensions": benign}), encoding="utf-8")
        assert mcp_selfcheck._pi_builtin_state(
            mcp_selfcheck._pi_override_tokens(settings), "builtin:mcp") is None, benign
        assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)], benign
        result = harness_onboard.write_config("pi", project)
        # `wrote` is empty on the SECOND and third pass — the entry is already right —
        # so the assertion is that the run neither refused nor failed to land the file.
        assert not result.refusals, (benign, result.refusals)
        assert result.wrote or result.planned, benign
        assert (home / ".pi" / "agent" / "mcp.json").exists(), benign

    # …and every form pi HONOURS still decides DISABLED, so no false green is added.
    for disabling in (["!**"], ["!*"], ["!builtin:*"], ["!builtin:mcp"],
                      ["-builtin:mcp"], ["-builtin:mcp", "+builtin:mcp"]):
        settings.write_text(json.dumps({"extensions": disabling}), encoding="utf-8")
        assert mcp_selfcheck._pi_builtin_state(
            mcp_selfcheck._pi_override_tokens(settings), "builtin:mcp") is False, (
            f"{disabling} must still disable the built-in")
        assert mcp_selfcheck.active_loaders("pi", project) == (), disabling
        refused = harness_onboard.write_config("pi", project)
        assert not refused.wrote and refused.refusals, disabling


def test_the_PROBED_verdict_still_names_the_LOADER(project, tmp_path, monkeypatch):
    """`check(live=True)` — the `mcp-status` default — must carry `Verdict.loader`.

    ⛔ MEASURED (round 9, P2): the probe branches carried `source`, `transport`,
    `configs_read`, `tier`, `tier_source` and `tier_origin` from the static verdict but
    NOT `loader`, so `classify` answered `pi-builtin` and `check(live=True)` answered
    `''` about the same file — inverted from the question "is this the file that
    RUNS", on exactly the path where a green is printed.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    harness_onboard.write_config("pi", project)
    assert (home / ".pi" / "agent" / "mcp.json").exists()

    static = mcp_selfcheck.classify("pi", project_dir=project)
    assert static.loader == "pi-builtin", static.line()
    # The bridge entry resolves but the live call cannot answer — the verdict is DOWN
    # and must STILL name the loader that owns the file.
    probed = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert probed.loader == "pi-builtin", (
        f"the probed verdict dropped the loader: loader={probed.loader!r} "
        f"status={probed.status} line={probed.line()}")


def test_a_PROJECT_settings_list_is_LAST_MATCH_WINS_and_the_GLOBAL_list_is_a_SET(
        project, tmp_path, monkeypatch):
    """pi applies TWO precedence rules, and one function for both was wrong both ways.

    ⛔ MEASURED (round 10, P2). `isEnabledByOverrides` — the SET rule (`!`, then `+`, then
    `-`, so `-` beats `+` whatever the order) — governs the GLOBAL list only
    (`dist/core/package-manager.js`: `projectEnabled ?? isEnabledByOverrides(path,
    globalSettings.extensions ?? [], globalBaseDir)`). A PROJECT list goes through
    `applyAutoloadDisabledPatterns`, which OVERWRITES per matching token in ARRAY order.
    Applying the set rule to both read `["-builtin:mcp","+builtin:mcp"]` in a trusted
    project as DISABLED (pi: enabled — a false block) and `["+builtin:mcp","!builtin:mcp"]`
    as ENABLED (pi: disabled — #14904 again, from the layer pi's own docs use for project
    overrides).
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    project_settings = project / ".pi" / "settings.json"
    project_settings.parent.mkdir(parents=True, exist_ok=True)
    _trust_store(home, {str(Path(project).resolve()): True})

    def builtin_disabled() -> bool:
        return mcp_selfcheck.pi_builtin_mcp_enabled(Path(project)) is False

    # PROJECT: last match wins.
    project_settings.write_text(
        json.dumps({"extensions": ["-builtin:mcp", "+builtin:mcp"]}), encoding="utf-8")
    assert not builtin_disabled(), (
        "a project list is last-match-wins: the trailing `+` re-enables it")
    project_settings.write_text(
        json.dumps({"extensions": ["+builtin:mcp", "!builtin:mcp"]}), encoding="utf-8")
    assert builtin_disabled(), (
        "…and a trailing `!` disables it, where the SET rule would have kept it on")

    # GLOBAL: the set rule — `-` beats `+` regardless of order.
    project_settings.unlink()
    global_settings = home / ".pi" / "agent" / "settings.json"
    for tokens, expected_disabled in ((["-builtin:mcp", "+builtin:mcp"], True),
                                      (["+builtin:mcp", "-builtin:mcp"], True)):
        global_settings.write_text(json.dumps({"extensions": tokens}),
                                   encoding="utf-8")
        assert builtin_disabled() is expected_disabled, tokens


def test_a_BUILTIN_scoped_token_does_not_hide_an_INSTALLED_extension(
        project, tmp_path, monkeypatch):
    """A `builtin:` token can never match an extension PATH, so it must not delegate.

    ⛔ MEASURED (round 12, P1): the path-form arm deferred on ANY override token, so
    `{"extensions": ["-builtin:codemode"]}` on a box WITH `mcp-client` installed made
    `pi_mcp_client_installed` answer `False` and `active_loaders` answer
    `['pi-builtin']`. pi's `matchesAnyExactPattern` compares the token against the
    resolved path / basename / baseDir-relative path, where an exact `builtin:` string
    can never equal one — the extension IS enabled and IS reproducible. The verdict then
    printed `loader-ignores-file` claiming the extension "is not active here" about a box
    pi runs it on, and `write_config` wrote the BUILTIN's layer while
    `_other_active_declaration` — which walks only CREDITED loaders — could not see the
    live duplicate it had just created.
    """
    home = _home_with_extension(tmp_path, monkeypatch)     # extension ON DISK
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["-builtin:codemode"]}), encoding="utf-8")

    assert mcp_selfcheck.pi_mcp_client_installed(project) is True
    assert [ld.name for ld in mcp_selfcheck.active_loaders("pi", project)] == [
        "mcp-client", "pi-builtin"]
    # …so `auto` targets the EXTENSION's layer, not the builtin's.
    result = harness_onboard.write_config("pi", project)
    assert any(p.endswith(".mcp.json") and "/.pi/" not in p for p in result.wrote), (
        result.wrote)
    assert not (home / ".pi" / "agent" / "mcp.json").exists(), (
        "the built-in's layer must not be written while its own token is what is there")

    # A PATH-form token still delegates, which is the whole point of the arm.
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["!extensions/mcp-client/index.ts"]}),
        encoding="utf-8")
    assert mcp_selfcheck.pi_mcp_client_installed(project) is False


def test_a_TAB_or_NEWLINE_inside_the_url_is_REMOVED_like_WHATWG(project, tmp_path,
                                                                monkeypatch):
    """WHATWG strips ASCII tab/LF/CR ANYWHERE in the URL, not only at its ends.

    ⛔ MEASURED (round 13, P2): `new URL("http://\\t/mcp")` is valid with hostname
    `mcp`, while a leading/trailing strip left an empty host and graded `entry-invalid`
    — a false block on a config pi loads, with a "fix the field" remedy that means
    finding an invisible character.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    for url in ("http://\t/mcp", "http://mcp/\t", "http://\n/mcp",
                "http://\r\n/mcp", "https://example.test/\tmcp"):
        entry = {"url": url, "headers": {"Authorization": "Bearer t"}}
        (home / ".pi" / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        assert mcp_selfcheck._entry_validation_error(entry) is None, (
            f"{url!r} is a URL pi accepts")


def test_every_PROBED_exit_carries_the_loader(project, tmp_path, monkeypatch):
    """Each `check()` arm that REBUILDS the verdict must carry `Verdict.loader`.

    ⛔ MEASURED (review round 14, P2 — the THIRD time this field was dropped): round 9
    carried it on the successful-PROBE arm only, and the three static-rebuild arms were
    left unpinned, so reverting them kept the whole suite green while `classify` answered
    `pi-builtin` and `check(live=True)` answered `''` about the SAME file — on the local
    stdio shape, which is the ordinary customer install. `Verdict.loader` is this PR's
    answer to "is this the file that RUNS" (#14904), so a pin per arm is the only thing
    that makes the next occurrence visible instead of silent.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    layer = home / ".pi" / "agent" / "mcp.json"

    # (a) LOCAL STDIO — the `resolves-unprobed` rebuild.
    layer.write_text(json.dumps({"mcpServers": {"tortoise": {
        "type": "stdio", "command": "python3", "args": ["-m", "http.server"],
        "exposure": "direct", "timeout": 60}}}), encoding="utf-8")
    static = mcp_selfcheck.classify("pi", project_dir=project)
    probed = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert static.loader == "pi-builtin", static.line()
    assert probed.loader == static.loader, (
        f"the local-stdio arm dropped the loader: {probed.status} "
        f"loader={probed.loader!r}")

    # (b) UNREPRODUCIBLE CREDENTIAL — the other rebuild.
    layer.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "http://127.0.0.1:9/mcp",
        "headers": {"Authorization": ""}}}}), encoding="utf-8")
    static = mcp_selfcheck.classify("pi", project_dir=project)
    probed = mcp_selfcheck.check("pi", project_dir=project, live=True)
    assert probed.loader == static.loader, (
        f"the no-credential arm dropped the loader: {probed.status} "
        f"loader={probed.loader!r}")
    assert static.loader == "pi-builtin", static.line()


def test_the_INSTALL_message_names_the_path_it_actually_wrote(tmp_path, monkeypatch):
    """The success sentence must derive pi's root, not spell `~/.pi/agent/extensions`.

    ⛔ MEASURED (review round 18, P2): this PR made pi's extension root
    `PI_CODING_AGENT_DIR`-relative, but the sentence printed the hardcoded default — so
    with `PI_CODING_AGENT_DIR=<sandbox>/custom/agent` the action lines wrote
    `<sandbox>/custom/agent/extensions/…` and the success line named
    `~/.pi/agent/extensions/…`, a directory holding nothing. A success claim about a
    concrete path has to name the path that was written.
    """
    from tortoise import __main__ as cli

    home = _home_without_extension(tmp_path, monkeypatch)

    # Default box: unchanged, and shortened under home.
    assert cli._display_pi_ext_file("seam.ts") == (
        "~/.pi/agent/extensions/seam.ts")

    # `~/…` value: follows it.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/sub/agent")
    assert cli._display_pi_ext_file("seam.ts") == "~/sub/agent/extensions/seam.ts"

    # Absolute value UNDER home: still shortened, but not to the default.
    agent = home / "custom" / "agent"
    agent.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    assert cli._display_pi_ext_file("seam.ts") == (
        "~/custom/agent/extensions/seam.ts")

    # Absolute value OUTSIDE home: absolute, because `~` would be a lie.
    outside = tmp_path / "outside-agent"
    outside.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(outside))
    shown = cli._display_pi_ext_file("seam.ts")
    assert shown == f"{outside}/extensions/seam.ts", shown
    assert "~/" not in shown


def test_an_UNRESOLVABLE_HOME_does_not_take_install_list_down(monkeypatch, capsys):
    """`install --list` is a CATALOGUE command: it must print on a box with no home.

    ⛔ MEASURED (review round 20, P1): deriving the path introduced an UNGUARDED
    `Path.home()`, which raises `RuntimeError` when `HOME` is `~` or a symlink loop — so

        $ env HOME='~' … python -m tortoise install --list
        Install failed: RuntimeError: Could not determine home directory.
        … 4 of 8 catalogue rows                                      rc=1

    where the parent of that change printed all 8, rc=0. `hook_install.
    _pi_extensions_relpath` is the ONE declaration that already answers this case
    (it runs at import time and must not raise), so the message delegates to it.
    """
    from tortoise import __main__ as cli

    # ⛔ THE REAL SHAPE, NOT A BROAD MONKEYPATCH: `HOME=~` makes `expanduser` unable to
    # resolve `~`, which is the RuntimeError the reviewer measured. Patching
    # `Path.home` wholesale would also change callers the defect does not touch.
    monkeypatch.setenv("HOME", "~")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)

    assert cli._display_pi_ext_file("seam.ts") == "~/.pi/agent/extensions/seam.ts"
    assert cli.main(["install", "--list"]) == 0
    out = capsys.readouterr().out
    assert "tortoise install pi" in out, out
    assert "extensions/" in out


def test_the_INSTALL_sentence_PRINTS_the_derived_path(tmp_path, monkeypatch, capsys):
    """The print() itself must carry the derived path — the helper alone is not the fix.

    ⛔ MEASURED (review round 20, P2): the round-18 change is the PRINTED sentence, but
    the round-18 test only called the helpers, so reverting
    `print(f"{_display_pi_ext_file(…)}: …")` to the old hardcoded
    `f"~/.pi/agent/extensions/{…}"` left the whole suite green. `install --list`
    reaches that same sentence without writing anything, so it is the cheap pin.
    """
    from tortoise import __main__ as cli

    home = _home_without_extension(tmp_path, monkeypatch)
    agent = home / "custom" / "agent"
    agent.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))

    assert cli.main(["install", "--list"]) == 0
    out = capsys.readouterr().out
    assert "~/custom/agent/extensions/" in out, out
    assert "~/.pi/agent/extensions" not in out, (
        "the row still spells the default pi root while the installer resolves "
        "PI_CODING_AGENT_DIR away from it")


def test_a_PROJECT_only_auth_entry_is_the_ENTRY_PI_DROPS(project, tmp_path, monkeypatch):
    """`auth` in a PROJECT file is refused by pi — alone or beside a user layer.

    ⛔ MEASURED (review round 19, P2): the project-scope `auth` test sat behind
    `len(layers) > 1`, so a project-only `.pi/mcp.json` carrying `url` + `auth` was
    graded as the LIVE config. With `headers` also present it reached
    `resolves-unprobed` and the `--live` default answered `OK` for an entry pi never
    registers (`loadMcpConfig` → `errors: ["… auth is only allowed in the global
    mcp.json"]`, `present: false`) — #14904's shape, on the config a human writes by
    copying a global entry into a project file. Without `headers` it was DOWN, but for
    the WRONG reason ("declares no credential"), whose remedy is the edit that turns it
    into the false green.
    """
    home = _home_without_extension(tmp_path, monkeypatch)
    _trust_store(home, {str(Path(project).resolve()): True})
    (project / ".pi").mkdir(parents=True, exist_ok=True)
    project_layer = project / ".pi" / "mcp.json"

    for entry in ({"url": "https://proj.test/mcp/", "auth": {"provider": "p"}},
                  {"url": "https://proj.test/mcp/", "auth": {"provider": "p"},
                   "headers": {"Authorization": "Bearer t"}}):
        project_layer.write_text(
            json.dumps({"mcpServers": {"tortoise": entry}}), encoding="utf-8")
        verdict = mcp_selfcheck.check("pi", project_dir=project, live=False)
        assert verdict.status == mcp_selfcheck.ENTRY_INVALID, (
            f"pi drops a project entry carrying `auth` — got {verdict.line()}")
        assert "auth is only allowed in the global" in verdict.line(), verdict.line()

    # ⛔ AND WITH A USER LAYER BESIDE IT, pi CONNECTS THAT ONE (round 20, P1). The gate
    # must stay scoped to the single-layer case: hoisted, it reported "nothing connects"
    # about a working config and `onboard` withheld the MCP-first instructions (#14607).
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://user.test/mcp/", "headers": {"Authorization": "Bearer t"}}}}),
        encoding="utf-8")
    project_layer.write_text(json.dumps({"mcpServers": {"tortoise": {
        "url": "https://proj.test/mcp/", "auth": {"provider": "p"},
        "headers": {"Authorization": "Bearer t"}}}}), encoding="utf-8")
    two_layer = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert two_layer.status != mcp_selfcheck.ENTRY_INVALID, (
        f"pi drops the PROJECT entry and connects the USER one — a DOWN here is false: "
        f"{two_layer.line()}")
    assert two_layer.source and two_layer.source.startswith(str(home)), (
        f"the verdict must name the layer pi actually connects: {two_layer.source}")

    # A USER-layer entry with `auth` is legal, and stays legal.
    project_layer.unlink()
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"tortoise": {
            "url": "https://user.test/mcp/", "auth": {"provider": "p"},
            "headers": {"Authorization": "Bearer t"}}}}), encoding="utf-8")
    legal = mcp_selfcheck.check("pi", project_dir=project, live=False)
    assert legal.status != mcp_selfcheck.ENTRY_INVALID, legal.line()
